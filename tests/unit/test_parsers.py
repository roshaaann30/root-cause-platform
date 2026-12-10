from services.ingestion.parsers import parse_span, parse_unstructured_file, parse_unstructured_line


def _raw(kind="SERVER", status="ERROR"):
    return {
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
        "parent_span_id": None,
        "name": "POST /charge",
        "kind": kind,
        "service": "payments",
        "start_ns": 1_700_000_000_000_000_000,
        "end_ns": 1_700_000_000_005_000_000,
        "status": status,
        "attributes": {"http.status_code": 500},
        "events": [
            {
                "name": "exception",
                "attributes": {
                    "exception.type": "KeyError",
                    "exception.message": "3",
                    "exception.stacktrace": "long",
                },
            }
        ],
    }


def test_span_normalization_keeps_exception_but_drops_stacktrace():
    row = parse_span(_raw())
    assert row["duration_ms"] == 5.0
    assert row["status_code"] == "ERROR" and row["http_status"] == 500
    assert row["attributes"]["exception.type"] == "KeyError"
    assert "exception.stacktrace" not in row["attributes"]


def test_internal_spans_are_skipped():
    assert parse_span(_raw(kind="INTERNAL")) is None


def test_unstructured_line_with_trace_id():
    rec = parse_unstructured_line("2026-12-09 10:45:40,123 WARN [orders] slow call trace_id=" + "f" * 32, "x")
    assert rec["level"] == "WARNING" and rec["service"] == "orders" and rec["trace_id"] == "f" * 32
    assert parse_unstructured_line("not a log line", "x") is None


def test_unstructured_tracebacks_attach_to_previous_record(tmp_path):
    p = tmp_path / "svc.stdout.log"
    p.write_text(
        '2026-12-09T10:00:00Z ERROR boom\nTraceback (most recent call last):\n  File "a.py", line 1\n'
        "2026-12-09T10:00:01Z INFO ok\n"
    )
    recs = parse_unstructured_file(p, "svc")
    assert len(recs) == 2 and "Traceback" in recs[0]["exception"] and recs[0]["service"] == "svc"
