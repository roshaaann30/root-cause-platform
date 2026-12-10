import numpy as np
import pandas as pd

from ml.baselines.detectors import ErrorRateDetector, LatencyDetector, ZScoreDetector
from ml.baselines.localization import HEURISTICS, deepest_anomalous
from ml.evaluation.metrics import binary_metrics, localization_summary, rank_of
from ml.features import FEATURE_NAMES, build_cube


def _cube(fault_at=20):
    rows = []
    rng = np.random.default_rng(0)
    for t in range(30):
        for svc in ("a", "b"):
            err = 30 if (svc == "b" and t >= fault_at) else int(rng.integers(0, 2))
            p95 = 400.0 if (svc == "a" and t >= fault_at) else float(50 + rng.normal(0, 2))
            rows.append(
                {
                    "service": svc,
                    "window_start": pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(seconds=5 * t),
                    "request_count": 200,
                    "error_count": err,
                    "latency_mean_ms": p95 * 0.5,
                    "latency_p50_ms": p95 * 0.4,
                    "latency_p95_ms": p95,
                    "latency_p99_ms": p95 * 1.2,
                    "cpu_percent": 20.0,
                    "memory_mb": 300.0,
                    "deploy_event": False,
                }
            )
    return build_cube(pd.DataFrame(rows), ["a", "b"])


def test_detectors_alarm_only_after_onset():
    cube = _cube()
    for det in (ZScoreDetector(threshold=5), LatencyDetector(threshold=0.4), ErrorRateDetector(threshold=6)):
        alarms = det.alarms(det.scores(cube)).any(axis=1)
        assert alarms[20:].any(), det.name
        assert not alarms[:20].any(), det.name


def test_min_consecutive_suppresses_single_blips():
    det = ZScoreDetector(threshold=1.0, min_consecutive=2)
    s = np.zeros((6, 1))
    s[2, 0] = 5
    assert not det.alarms(s).any()
    s[3, 0] = 5
    assert det.alarms(s)[3, 0]


def test_deepest_anomalous_prefers_callee_with_healthy_dependencies():
    F = {n: i for i, n in enumerate(FEATURE_NAMES)}
    X = np.zeros((3, len(FEATURE_NAMES)), dtype=np.float32)
    X[:, F["z_err_rate"]] = [3.0, 3.0, 0.0]  # 0 -> 1 -> 2 ; 1 is origin, 0 propagates
    ei = np.array([[0, 1], [1, 2]])
    scores = deepest_anomalous(X, ei, ["gateway", "service", "database"], np.random.default_rng(0))
    assert rank_of(scores, 1) == 1
    assert set(HEURISTICS) >= {"random", "graph_pagerank"}


def test_metrics():
    assert localization_summary([1, 2, 4])["top3"] == 2 / 3
    assert rank_of(np.array([0.1, 0.5, 0.5]), 1) == 2  # pessimistic ties
    m = binary_metrics(np.array([1, 1, 0, 0]), np.array([1, 0, 1, 0]))
    assert m["precision"] == 0.5 and m["recall"] == 0.5 and m["tn"] == 1
