"""OpenTelemetry tracing, structured JSON logs, Prometheus metrics and process stats.

Every service writes three local telemetry streams (JSONL) into ``SHOPAPP_TELEMETRY_DIR``:

* ``<service>.spans.jsonl`` - finished OpenTelemetry spans (via a custom SpanExporter)
* ``<service>.log.jsonl``   - structured application logs correlated with trace/span ids
* ``<service>.proc.jsonl``  - 1 Hz process CPU / RSS samples

If ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, spans are *also* exported over OTLP/HTTP to a
collector (used by the docker-compose deployment with the OpenTelemetry Collector).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter("shopapp_requests_total", "HTTP requests", ["service", "route", "status"])
LATENCY = Histogram(
    "shopapp_request_latency_seconds",
    "HTTP request latency",
    ["service", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
CPU = Gauge("shopapp_process_cpu_percent", "Process CPU percent", ["service"])
RSS = Gauge("shopapp_process_rss_mb", "Process resident memory (MB)", ["service"])


def telemetry_dir() -> Path:
    path = Path(os.environ.get("SHOPAPP_TELEMETRY_DIR", "./telemetry"))
    path.mkdir(parents=True, exist_ok=True)
    return path


class _JsonlWriter:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, default=str)
        with self._lock, self._path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


class JsonlSpanExporter(SpanExporter):
    """Writes finished spans as one JSON object per line."""

    def __init__(self, path: Path) -> None:
        self._writer = _JsonlWriter(path)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        for span in spans:
            ctx = span.get_span_context()
            parent = span.parent
            self._writer.write(
                {
                    "trace_id": f"{ctx.trace_id:032x}",
                    "span_id": f"{ctx.span_id:016x}",
                    "parent_span_id": f"{parent.span_id:016x}" if parent else None,
                    "name": span.name,
                    "kind": span.kind.name if span.kind else "INTERNAL",
                    "service": span.resource.attributes.get("service.name"),
                    "start_ns": span.start_time,
                    "end_ns": span.end_time,
                    "status": span.status.status_code.name,
                    "status_message": span.status.description,
                    "attributes": dict(span.attributes or {}),
                    "events": [
                        {"name": e.name, "ts_ns": e.timestamp, "attributes": dict(e.attributes or {})}
                        for e in span.events
                    ],
                }
            )
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:  # pragma: no cover - nothing to release
        return None


class JsonLogHandler(logging.Handler):
    """Structured log handler that stamps the active trace/span id onto every record."""

    def __init__(self, service: str, path: Path) -> None:
        super().__init__()
        self.service = service
        self._writer = _JsonlWriter(path)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            span_ctx = trace.get_current_span().get_span_context()
            payload: dict[str, Any] = {
                "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
                "service": self.service,
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "trace_id": f"{span_ctx.trace_id:032x}" if span_ctx.is_valid else None,
                "span_id": f"{span_ctx.span_id:016x}" if span_ctx.is_valid else None,
            }
            extra = getattr(record, "ctx", None)
            if isinstance(extra, dict):
                payload["attributes"] = extra
            if record.exc_info:
                payload["exception"] = logging.Formatter().formatException(record.exc_info)
            self._writer.write(payload)
        except Exception:  # pragma: no cover - logging must never crash the service
            self.handleError(record)


def _process_sampler(service: str, path: Path, interval: float = 1.0) -> None:
    import psutil

    proc = psutil.Process()
    proc.cpu_percent(None)
    writer = _JsonlWriter(path)
    while True:
        time.sleep(interval)
        cpu = proc.cpu_percent(None)
        rss = proc.memory_info().rss / (1024 * 1024)
        CPU.labels(service).set(cpu)
        RSS.labels(service).set(rss)
        writer.write(
            {"ts": datetime.now(UTC).isoformat(), "service": service, "cpu_percent": cpu, "rss_mb": rss}
        )


def setup_telemetry(service: str, *, sample_process: bool = True) -> trace.Tracer:
    out = telemetry_dir()
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(
        BatchSpanProcessor(JsonlSpanExporter(out / f"{service}.spans.jsonl"), schedule_delay_millis=500)
    )
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    logger = logging.getLogger("shopapp")
    logger.setLevel(logging.INFO)
    if not any(isinstance(h, JsonLogHandler) for h in logger.handlers):
        logger.addHandler(JsonLogHandler(service, out / f"{service}.log.jsonl"))
    logger.propagate = False

    if sample_process:
        threading.Thread(
            target=_process_sampler, args=(service, out / f"{service}.proc.jsonl"), daemon=True
        ).start()
    return trace.get_tracer(f"shopapp.{service}")
