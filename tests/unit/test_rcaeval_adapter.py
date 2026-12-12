"""RCAEval -> service_windows adapter, on a synthetic case in the benchmark's documented layout."""

from __future__ import annotations

import json

import numpy as np
import pytest

from evaluation.run_external_eval import rank_case
from ml.external.rcaeval import parse_name, read_case, to_service_windows

SERVICES = ["frontend", "checkoutservice", "cartservice", "paymentservice", "redis"]


@pytest.fixture
def case_dir(tmp_path):
    rng = np.random.default_rng(3)
    t0, n, inject = 1_700_000_000, 600, 1_700_000_400
    metrics = {}
    for s in SERVICES:
        cpu = rng.normal(10, 1, n)
        lat = rng.normal(0.02, 0.002, n)
        if s == "checkoutservice":  # the injected fault: CPU hog and slow responses after injection
            cpu[400 - 0 :] += 80
            lat[400:] += 0.4
        metrics[f"{s}_cpu"] = [[t0 + i, float(cpu[i])] for i in range(n)]
        metrics[f"{s}_mem"] = [[t0 + i, 5e7] for i in range(n)]
        metrics[f"{s}_workload"] = [[t0 + i, 20.0] for i in range(n)]
        metrics[f"{s}_latency-50"] = [[t0 + i, float(lat[i])] for i in range(n)]
        metrics[f"{s}_latency-90"] = [[t0 + i, float(lat[i] * 1.5)] for i in range(n)]
    d = tmp_path / "re2ob_checkoutservice_cpu_1"
    d.mkdir()
    (d / "metrics.json").write_text(json.dumps(metrics))
    (d / "inject_time.txt").write_text(str(inject))
    return d


def test_case_name_is_parsed():
    assert parse_name("re2ob_checkoutservice_cpu_1") == ("ob", "checkoutservice", "cpu")
    assert parse_name("re3tt_ts-order-service_f2_3") == ("tt", "ts-order-service", "f2")


def test_windows_follow_the_platform_schema(case_dir):
    w = to_service_windows(read_case(case_dir).metrics, window_s=5)
    assert set(w["service"]) == set(SERVICES)
    assert len(w) == len(SERVICES) * 120
    row = w[(w.service == "frontend")].iloc[0]
    assert row.request_count == 100  # 20 req/s x 5 s
    assert row.latency_p95_ms == pytest.approx(30, rel=0.2)  # p90 in seconds -> ms
    assert row.memory_mb == pytest.approx(5e7 / 2**20)


def test_case_is_ranked_and_the_injected_service_found(case_dir):
    r = rank_case(case_dir)
    assert r["root"] == "checkoutservice" and r["graph_edges"] > 0
    assert r["ranks"]["zscore_sum"] == 1


def test_mapping_variants_change_only_what_they_claim(case_dir):
    df = read_case(case_dir).metrics
    base = to_service_windows(df, variant="baseline")
    tails = to_service_windows(df, variant="p50_tails")
    assert (tails["latency_p95_ms"] == tails["latency_p50_ms"]).all()
    assert (tails["cpu_percent"] == base["cpu_percent"]).all()
    assert (to_service_windows(df, variant="no_errors")["error_count"] == 0).all()
    from ml.external.rcaeval import graph_for

    assert graph_for("ob", SERVICES, variant="no_graph")[1].shape[1] == 0
    assert graph_for("ob", SERVICES)[1].shape[1] > 0
    with pytest.raises(ValueError):
        to_service_windows(df, variant="tuned")
