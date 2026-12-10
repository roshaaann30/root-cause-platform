from datetime import UTC, datetime, timedelta

import pandas as pd

from services.ingestion.aggregate import dependencies_from_spans, windows_from_spans

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _spans():
    rows = []
    for sec in range(0, 30):
        for i in range(10):
            err = sec >= 20 and i < 3
            rows.append(
                {
                    "service": "payments",
                    "kind": "SERVER",
                    "peer_service": None,
                    "start_time": T0 + timedelta(seconds=sec, milliseconds=i),
                    "duration_ms": 10 + i,
                    "status_code": "ERROR" if err else "OK",
                }
            )
            rows.append(
                {
                    "service": "orders",
                    "kind": "CLIENT",
                    "peer_service": "payments",
                    "start_time": T0 + timedelta(seconds=sec),
                    "duration_ms": 12,
                    "status_code": "OK",
                }
            )
            rows.append(
                {
                    "service": "inventory",
                    "kind": "CLIENT",
                    "peer_service": "inventory-db",
                    "start_time": T0 + timedelta(seconds=sec),
                    "duration_ms": 3,
                    "status_code": "OK",
                }
            )
    return pd.DataFrame(rows)


def test_windows_drop_partial_edges_and_count_errors():
    w = windows_from_spans(_spans(), None, [("payments", T0 + timedelta(seconds=21))], {"inventory-db"}, 5)
    pay = w[w.service == "payments"].reset_index(drop=True)
    assert len(pay) == 4  # 6 windows minus the partial first and last
    assert pay.request_count.tolist() == [50, 50, 50, 50]
    assert pay.error_count.tolist() == [0, 0, 0, 15]
    assert pay.deploy_event.tolist() == [False, False, False, True]
    assert set(w.service) == {"payments", "inventory-db"}  # databases become nodes via client spans


def test_dependencies_from_client_spans():
    deps = dependencies_from_spans(_spans())
    assert set(map(tuple, deps[["source", "target"]].values)) == {
        ("orders", "payments"),
        ("inventory", "inventory-db"),
    }
