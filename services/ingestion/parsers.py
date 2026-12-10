"""Parsers for spans, structured logs, unstructured log lines and process samples."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rcp.logging import get_logger

log = get_logger(__name__)

# e.g. "2026-12-09 10:45:40,123 ERROR [payments] something broke"
_UNSTRUCTURED = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s+"
    r"(?P<level>DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL)\s+"
    r"(?:\[(?P<service>[\w.-]+)\]\s+)?(?P<message>.*)$"
)
_TRACE_ID = re.compile(r"trace[_-]?id[=:]\s*([0-9a-f]{32})", re.I)


def _ns_to_dt(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1e9, tz=UTC)


def _parse_ts(value: str) -> datetime:
    ts = datetime.fromisoformat(value.replace("Z", "+00:00").replace(",", "."))
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                log.warning("skipping malformed json line", extra={"file": str(path), "line": lineno})


def parse_span(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an exported OTel span. Returns None for spans we do not persist."""
    kind = raw.get("kind", "INTERNAL")
    if kind not in ("SERVER", "CLIENT"):
        return None
    attrs = raw.get("attributes") or {}
    start, end = int(raw["start_ns"]), int(raw["end_ns"])
    events = raw.get("events") or []
    exc = next((e for e in events if e.get("name") == "exception"), None)
    if exc:
        attrs = {
            **attrs,
            "exception.type": exc["attributes"].get("exception.type"),
            "exception.message": exc["attributes"].get("exception.message"),
        }
    return {
        "span_id": raw["span_id"],
        "trace_id": raw["trace_id"],
        "parent_span_id": raw.get("parent_span_id"),
        "service": raw.get("service") or attrs.get("service.name") or "unknown",
        "name": raw["name"][:256],
        "kind": kind,
        "start_time": _ns_to_dt(start),
        "end_time": _ns_to_dt(end),
        "duration_ms": (end - start) / 1e6,
        "status_code": raw.get("status", "UNSET"),
        "http_status": attrs.get("http.status_code"),
        "peer_service": attrs.get("peer.service"),
        "attributes": {k: v for k, v in attrs.items() if k != "exception.stacktrace"},
    }


def parse_structured_log(raw: dict[str, Any], default_service: str) -> dict[str, Any]:
    return {
        "ts": _parse_ts(raw["ts"]),
        "service": raw.get("service") or default_service,
        "level": (raw.get("level") or "INFO").upper(),
        "message": raw.get("message", ""),
        "logger": raw.get("logger"),
        "trace_id": raw.get("trace_id"),
        "span_id": raw.get("span_id"),
        "exception": raw.get("exception"),
        "attributes": raw.get("attributes") or {},
        "raw": False,
    }


def parse_unstructured_line(line: str, default_service: str) -> dict[str, Any] | None:
    m = _UNSTRUCTURED.match(line.strip())
    if not m:
        return None
    level = m["level"].upper()
    trace = _TRACE_ID.search(m["message"])
    return {
        "ts": _parse_ts(m["ts"]),
        "service": m["service"] or default_service,
        "level": "WARNING" if level == "WARN" else ("CRITICAL" if level == "FATAL" else level),
        "message": m["message"],
        "logger": None,
        "trace_id": trace.group(1) if trace else None,
        "span_id": None,
        "exception": None,
        "attributes": {},
        "raw": True,
    }


def parse_unstructured_file(path: Path, default_service: str) -> list[dict[str, Any]]:
    """Parse plain-text logs; continuation lines (e.g. tracebacks) attach to the previous record."""
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parsed = parse_unstructured_line(line, default_service)
            if parsed:
                records.append(parsed)
            elif records and line.strip():
                prev = records[-1]
                prev["exception"] = (prev["exception"] or "") + line
    return records
