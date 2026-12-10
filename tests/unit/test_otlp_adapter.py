"""OTLP/JSON (OpenTelemetry Collector file exporter) spans are converted into the platform's records."""

import json

from services.ingestion.otlp import iter_otlp_file, otlp_to_native
from services.ingestion.parsers import parse_span

REQUEST = {
    "resourceSpans": [
        {
            "resource": {
                "attributes": [{"key": "service.name", "value": {"stringValue": "checkoutservice"}}]
            },
            "scopeSpans": [
                {
                    "scope": {"name": "grpc"},
                    "spans": [
                        {
                            "traceId": "5b8efff798038103d269b633813fc60c",
                            "spanId": "eee19b7ec3c1b174",
                            "parentSpanId": "",
                            "name": "hipstershop.CheckoutService/PlaceOrder",
                            "kind": 2,
                            "startTimeUnixNano": "1765360000000000000",
                            "endTimeUnixNano": "1765360000250000000",
                            "attributes": [
                                {"key": "rpc.system", "value": {"stringValue": "grpc"}},
                                {"key": "http.status_code", "value": {"intValue": "500"}},
                            ],
                            "events": [
                                {
                                    "name": "exception",
                                    "attributes": [
                                        {"key": "exception.type", "value": {"stringValue": "RpcError"}},
                                        {
                                            "key": "exception.message",
                                            "value": {"stringValue": "payment declined"},
                                        },
                                    ],
                                }
                            ],
                            "status": {"code": 2, "message": "boom"},
                        },
                        {
                            "traceId": "5b8efff798038103d269b633813fc60c",
                            "spanId": "aaa19b7ec3c1b175",
                            "parentSpanId": "eee19b7ec3c1b174",
                            "name": "hipstershop.PaymentService/Charge",
                            "kind": 3,
                            "startTimeUnixNano": "1765360000010000000",
                            "endTimeUnixNano": "1765360000200000000",
                            "attributes": [
                                {
                                    "key": "rpc.service",
                                    "value": {"stringValue": "hipstershop.PaymentService"},
                                },
                                {"key": "server.address", "value": {"stringValue": "paymentservice:50051"}},
                            ],
                            "status": {},
                        },
                        {
                            "traceId": "5b8efff798038103d269b633813fc60c",
                            "spanId": "bbb19b7ec3c1b176",
                            "name": "internal",
                            "kind": 1,
                            "startTimeUnixNano": "1",
                            "endTimeUnixNano": "2",
                        },
                    ],
                }
            ],
        }
    ]
}


def test_server_span_with_error_and_exception():
    spans = list(otlp_to_native(REQUEST))
    row = parse_span(spans[0])
    assert row["service"] == "checkoutservice" and row["kind"] == "SERVER" and row["status_code"] == "ERROR"
    assert row["parent_span_id"] is None and row["http_status"] == 500
    assert abs(row["duration_ms"] - 250.0) < 1e-6
    assert row["attributes"]["exception.type"] == "RpcError"


def test_client_span_peer_service_is_derived_from_semconv_attributes():
    row = parse_span(list(otlp_to_native(REQUEST))[1])
    assert row["kind"] == "CLIENT" and row["peer_service"] == "paymentservice"
    assert row["parent_span_id"] == "eee19b7ec3c1b174"


def test_internal_spans_are_dropped_and_file_reader_streams_requests(tmp_path):
    assert parse_span(list(otlp_to_native(REQUEST))[2]) is None
    f = tmp_path / "collector.otlp.jsonl"
    f.write_text(json.dumps(REQUEST) + "\n" + json.dumps({"resourceSpans": []}) + "\nnot json\n")
    assert len(list(iter_otlp_file(f))) == 3


def test_enum_names_are_accepted():
    req = json.loads(json.dumps(REQUEST))
    sp = req["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    sp["kind"], sp["status"] = "SPAN_KIND_SERVER", {"code": "STATUS_CODE_ERROR"}
    row = parse_span(list(otlp_to_native(req))[0])
    assert row["kind"] == "SERVER" and row["status_code"] == "ERROR"
