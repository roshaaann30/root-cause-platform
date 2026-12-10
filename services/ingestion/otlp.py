"""Adapter: OpenTelemetry Collector `file` exporter output (OTLP/JSON) -> the platform's span records.

The collector writes one ``ExportTraceServiceRequest`` JSON object per line::

    {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "cart"}}]},
                        "scopeSpans": [{"spans": [{"traceId": "...", "spanId": "...", "parentSpanId": "...",
                                                   "name": "...", "kind": 2, "startTimeUnixNano": "...",
                                                   "endTimeUnixNano": "...", "attributes": [...],
                                                   "events": [...], "status": {"code": 2, "message": "..."}}]}]}]}

This makes any OTel-instrumented application ingestible (e.g. Online Boutique or Train-Ticket with a collector),
not only the bundled shopapp, whose services write the platform's own JSONL format.
Mapping follows the OTLP/JSON encoding: ids are hex strings, 64-bit integers are strings, enums are numbers.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from services.ingestion.parsers import iter_jsonl

KIND = {0: "INTERNAL", 1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}
STATUS = {0: "UNSET", 1: "OK", 2: "ERROR"}
# attribute keys that name the callee of a CLIENT span, in order of preference (old and new semconv)
PEER_KEYS = ("peer.service", "server.address", "net.peer.name", "rpc.service", "db.system")


def _value(v: dict[str, Any]) -> Any:
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in v:
            return v[key]
    if "intValue" in v:
        return int(v["intValue"])
    if "arrayValue" in v:
        return [_value(x) for x in v["arrayValue"].get("values", [])]
    return None


def _attrs(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {a["key"]: _value(a.get("value", {})) for a in items or [] if "key" in a}


def _kind(k: Any) -> str:
    if isinstance(k, str):  # some exporters emit the enum name
        return k.removeprefix("SPAN_KIND_")
    return KIND.get(int(k or 0), "INTERNAL")


def otlp_to_native(request: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield spans in the shape ``parsers.parse_span`` expects."""
    for rs in request.get("resourceSpans", []):
        resource = _attrs((rs.get("resource") or {}).get("attributes"))
        service = str(resource.get("service.name") or "unknown")
        for ss in rs.get("scopeSpans", []) or rs.get("instrumentationLibrarySpans", []):
            for sp in ss.get("spans", []):
                attrs = _attrs(sp.get("attributes"))
                kind = _kind(sp.get("kind"))
                if kind == "CLIENT" and "peer.service" not in attrs:
                    peer = next((attrs[k] for k in PEER_KEYS if attrs.get(k)), None)
                    if peer is not None:
                        attrs["peer.service"] = str(peer).split(":")[0].split(".")[0]
                status = sp.get("status") or {}
                code = status.get("code", 0)
                yield {
                    "trace_id": sp["traceId"],
                    "span_id": sp["spanId"],
                    "parent_span_id": sp.get("parentSpanId") or None,
                    "service": service,
                    "name": sp.get("name", ""),
                    "kind": kind,
                    "start_ns": int(sp["startTimeUnixNano"]),
                    "end_ns": int(sp["endTimeUnixNano"]),
                    "status": STATUS.get(int(code), "UNSET")
                    if not isinstance(code, str)
                    else code.removeprefix("STATUS_CODE_"),
                    "attributes": attrs,
                    "events": [
                        {"name": e.get("name"), "attributes": _attrs(e.get("attributes"))}
                        for e in sp.get("events", []) or []
                    ],
                }


def iter_otlp_file(path: Path) -> Iterator[dict[str, Any]]:
    for request in iter_jsonl(path):
        yield from otlp_to_native(request)
