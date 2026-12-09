"""Streaming anomaly detectors over per-service metric windows.

Each detector maps a MetricCube to a score matrix [T, n] where window t is compared only with
a trailing baseline of earlier windows (no look-ahead). A window alarms for a service when the
score exceeds a threshold calibrated on the validation split; ``min_consecutive`` suppresses
single-window blips.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field

import numpy as np
from sklearn.ensemble import IsolationForest

from ml.features import _FLOORS, METRICS, MetricCube


def rolling_z(cube: MetricCube, lookback: int = 12, min_history: int = 4) -> dict[str, np.ndarray]:
    """Robust z of window t against windows [t-lookback, t). NaN where history is too short."""
    T, n = cube.values[METRICS[0]].shape
    out: dict[str, np.ndarray] = {}
    warnings.filterwarnings("ignore", message="All-NaN slice", category=RuntimeWarning)
    warnings.filterwarnings("ignore", message="Mean of empty slice", category=RuntimeWarning)
    for m in METRICS:
        arr = cube.values[m]
        z = np.full((T, n), np.nan)
        for t in range(min_history, T):
            hist = arr[max(0, t - lookback) : t]
            med = np.nanmedian(hist, axis=0)
            mad = np.nanmedian(np.abs(hist - med), axis=0) * 1.4826
            scale = np.maximum(np.nan_to_num(mad, nan=_FLOORS[m]), _FLOORS[m])
            z[t] = (arr[t] - med) / scale
        out[m] = z
    return out


def _err_binomial(cube: MetricCube, lookback: int = 12, min_history: int = 4) -> np.ndarray:
    err = cube.values["err_rate"]
    req = np.expm1(cube.values["req"])
    T, n = err.shape
    s = np.full((T, n), np.nan)
    for t in range(min_history, T):
        base = np.nanmean(err[max(0, t - lookback) : t], axis=0)
        p = np.clip(np.nan_to_num(base), 0.002, 0.99)
        se = np.sqrt(p * (1 - p) / np.maximum(req[t], 1))
        s[t] = (err[t] - p) / se
    return s


@dataclass
class Detector:
    name: str
    threshold: float = 3.0
    min_consecutive: int = 1
    lookback: int = 12

    def scores(self, cube: MetricCube) -> np.ndarray:  # pragma: no cover - abstract
        raise NotImplementedError

    def alarms(self, scores: np.ndarray) -> np.ndarray:
        """Boolean [T, n]: score above threshold for ``min_consecutive`` consecutive windows."""
        over = np.nan_to_num(scores, nan=-np.inf) > self.threshold
        if self.min_consecutive <= 1:
            return over
        run = np.zeros_like(over, dtype=int)
        for t in range(over.shape[0]):
            run[t] = np.where(over[t], (run[t - 1] if t else 0) + 1, 0)
        return run >= self.min_consecutive


@dataclass
class ZScoreDetector(Detector):
    """Max robust z over error rate and tail latency."""

    name: str = "zscore"

    def scores(self, cube: MetricCube) -> np.ndarray:
        z = rolling_z(cube, self.lookback)
        return np.fmax(np.fmax(z["err_rate"], z["lat_p95"]), z["lat_p99"])


@dataclass
class LatencyDetector(Detector):
    """p95 latency log-ratio vs trailing median, gated by a 15 ms absolute increase."""

    name: str = "latency"
    threshold: float = 0.4

    def scores(self, cube: MetricCube) -> np.ndarray:
        lp = cube.values["lat_p95"]
        T, n = lp.shape
        s = np.full((T, n), np.nan)
        for t in range(4, T):
            med = np.nanmedian(lp[max(0, t - self.lookback) : t], axis=0)
            diff_ms = np.expm1(lp[t]) - np.expm1(med)
            s[t] = np.where(diff_ms > 15, lp[t] - med, 0.0)
        return s


@dataclass
class ErrorRateDetector(Detector):
    """Binomial z-test of the window error rate against the trailing error rate."""

    name: str = "error_rate"
    threshold: float = 4.0

    def scores(self, cube: MetricCube) -> np.ndarray:
        return _err_binomial(cube, self.lookback)


@dataclass
class IsolationForestDetector(Detector):
    """Isolation Forest over per-(window, service) rolling-z vectors of all metrics."""

    name: str = "isolation_forest"
    threshold: float = 0.55
    n_estimators: int = 200
    model: IsolationForest | None = field(default=None, repr=False)

    @staticmethod
    def vectors(cube: MetricCube, lookback: int = 12) -> np.ndarray:
        z = rolling_z(cube, lookback)
        stack = np.stack([np.sign(z[m]) * np.log1p(np.abs(z[m])) for m in METRICS], axis=-1)  # [T,n,M]
        return np.nan_to_num(stack, nan=0.0)

    def fit(self, cubes: list[MetricCube], seed: int = 0) -> IsolationForestDetector:
        rows = [self.vectors(c, self.lookback)[4:].reshape(-1, len(METRICS)) for c in cubes]
        X = np.concatenate(rows)
        self.model = IsolationForest(n_estimators=self.n_estimators, random_state=seed, n_jobs=-1).fit(X)
        return self

    def scores(self, cube: MetricCube) -> np.ndarray:
        assert self.model is not None, "fit() first"
        v = self.vectors(cube, self.lookback)
        T, n, M = v.shape
        s = -self.model.score_samples(v.reshape(-1, M)).reshape(T, n)
        s[:4] = np.nan
        return s


ALL_DETECTORS = [ZScoreDetector, LatencyDetector, ErrorRateDetector, IsolationForestDetector]
