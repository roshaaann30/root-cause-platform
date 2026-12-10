"""Non-learned root-cause localization baselines: statistical and graph heuristics.

Every method maps (node features X, call edges, kinds) to a score per node; higher = more
likely to be the root cause.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
from sklearn.ensemble import IsolationForest

from ml.features import FEATURE_NAMES

F = {name: i for i, name in enumerate(FEATURE_NAMES)}
Scorer = Callable[[np.ndarray, np.ndarray, list[str], np.random.Generator], np.ndarray]


def anomaly_strength(X: np.ndarray) -> np.ndarray:
    """Per-node anomaly in [0, 1) from the strongest positive symptom (signed-log z space)."""
    sym = np.stack(
        [
            X[:, F["z_err_rate"]],
            X[:, F["z_lat_p95"]],
            X[:, F["z_lat_p99"]],
            X[:, F["z_cpu"]],
            X[:, F["z_mem"]],
        ],
        axis=1,
    )
    s = np.clip(sym, 0, None).max(axis=1)  # slog(z); 1.4 ~ z=3
    return 1 - np.exp(-np.clip(s - 1.0, 0, None))


def random_scores(X, ei, kinds, rng):
    return rng.random(X.shape[0])


def max_error(X, ei, kinds, rng):
    return X[:, F["z_err_rate"]] + 5 * X[:, F["d_err_rate"]] + 1e-3 * rng.random(X.shape[0])


def max_latency(X, ei, kinds, rng):
    return X[:, F["z_lat_p95"]] + 1e-3 * rng.random(X.shape[0])


def zscore_sum(X, ei, kinds, rng):
    cols = [F[f"z_{m}"] for m in ("err_rate", "lat_p95", "lat_p99", "lat_mean", "cpu", "mem")]
    return np.clip(X[:, cols], 0, None).sum(axis=1) + 1e-3 * rng.random(X.shape[0])


def deepest_anomalous(X, ei, kinds, rng, gamma: float = 0.9):
    """Anomalous nodes whose callees are healthy are likely origins (symptoms flow upstream)."""
    a = anomaly_strength(X)
    n = X.shape[0]
    max_callee = np.zeros(n)
    for s, d in ei.T:
        max_callee[s] = max(max_callee[s], a[d])
    return a * (1 - gamma * max_callee) + 0.01 * a + 1e-4 * rng.random(n)


def pagerank_rca(X, ei, kinds, rng, damping: float = 0.85, back: float = 0.25, iters: int = 100):
    """MicroRCA-style personalized PageRank: walks drift toward anomalous callees."""
    a = anomaly_strength(X) + 1e-3
    n = X.shape[0]
    W = np.zeros((n, n))
    for s, d in ei.T:
        W[s, d] += a[d]  # caller -> anomalous callee
        W[d, s] += back * a[s]  # weak backward edge
    W += np.diag(a * 0.5)  # stay if self anomalous
    rows = W.sum(axis=1, keepdims=True)
    P = np.where(rows > 0, W / np.maximum(rows, 1e-12), 1.0 / n)
    pers = a / a.sum()
    r = np.full(n, 1.0 / n)
    for _ in range(iters):
        r = damping * r @ P + (1 - damping) * pers
    return r + 1e-6 * rng.random(n)


class IsolationForestLocalizer:
    """Rank nodes by Isolation-Forest outlierness of their feature vectors (fit on healthy nodes)."""

    def __init__(self, seed: int = 0) -> None:
        self.model = IsolationForest(n_estimators=300, random_state=seed, n_jobs=-1)

    def fit(self, healthy_features: np.ndarray) -> IsolationForestLocalizer:
        self.model.fit(healthy_features[:, : F["deploy_recent"]])
        return self

    def __call__(self, X, ei, kinds, rng):
        return -self.model.score_samples(X[:, : F["deploy_recent"]]) + 1e-6 * rng.random(X.shape[0])


HEURISTICS: dict[str, Scorer] = {
    "random": random_scores,
    "max_error_rate": max_error,
    "max_latency": max_latency,
    "zscore_sum": zscore_sum,
    "graph_deepest_anomalous": deepest_anomalous,
    "graph_pagerank": pagerank_rca,
}
