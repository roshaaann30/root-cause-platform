"""Feature engineering shared by detectors, baselines, GNNs and the live platform.

All features are *relative to each service's own pre-incident baseline* (robust z-scores and
log-ratios). This makes them comparable across services with very different absolute latency
or traffic, and lets models trained on simulated systems be applied to the live system.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np
import pandas as pd

METRICS = ["err_rate", "lat_mean", "lat_p50", "lat_p95", "lat_p99", "req", "cpu", "mem"]
# z-score floors (in each metric's transformed space) avoid division by ~0 dispersion
_FLOORS = {
    "err_rate": 0.005,
    "lat_mean": 0.05,
    "lat_p50": 0.05,
    "lat_p95": 0.05,
    "lat_p99": 0.05,
    "req": 0.05,
    "cpu": 2.0,
    "mem": 10.0,
}

FEATURE_NAMES = (
    [f"z_{m}" for m in METRICS]
    + ["d_err_rate", "lr_lat_p95", "lr_lat_p50", "lr_req", "mem_slope", "err_rate_now"]
    + ["deploy_recent"]
    + ["kind_gateway", "kind_service", "kind_database", "log_in_degree", "log_out_degree"]
)
FEATURE_GROUPS = {
    "errors": ["z_err_rate", "d_err_rate", "err_rate_now"],
    "latency": ["z_lat_mean", "z_lat_p50", "z_lat_p95", "z_lat_p99", "lr_lat_p95", "lr_lat_p50"],
    "traffic": ["z_req", "lr_req"],
    "resource": ["z_cpu", "z_mem", "mem_slope"],
    "deploy": ["deploy_recent"],
    "structure": ["kind_gateway", "kind_service", "kind_database", "log_in_degree", "log_out_degree"],
}


@dataclass
class MetricCube:
    """Metrics as [T, n] arrays aligned with ``names``."""

    names: list[str]
    times: list[pd.Timestamp]
    values: dict[str, np.ndarray]
    deploy: np.ndarray


def build_cube(windows: pd.DataFrame, names: list[str]) -> MetricCube:
    w = windows.copy()
    w["err_rate"] = np.where(w["request_count"] > 0, w["error_count"] / w["request_count"].clip(lower=1), 0.0)
    for col, m in [
        ("latency_mean_ms", "lat_mean"),
        ("latency_p50_ms", "lat_p50"),
        ("latency_p95_ms", "lat_p95"),
        ("latency_p99_ms", "lat_p99"),
    ]:
        w[m] = np.log1p(w[col].astype(float))
    w["req"] = np.log1p(w["request_count"].astype(float))
    w["cpu"] = w["cpu_percent"].astype(float)
    w["mem"] = w["memory_mb"].astype(float)
    times = sorted(w["window_start"].unique())
    values = {}
    for m in METRICS:
        piv = w.pivot_table(index="window_start", columns="service", values=m, aggfunc="mean")
        piv = piv.reindex(index=times, columns=names)
        values[m] = piv.to_numpy(dtype=float)
    dep = w.pivot_table(index="window_start", columns="service", values="deploy_event", aggfunc="max")
    dep = dep.reindex(index=times, columns=names).fillna(False).to_numpy(dtype=bool)
    return MetricCube(names, list(times), values, dep)


def _robust(base: np.ndarray, floor: float) -> tuple[np.ndarray, np.ndarray]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN columns = unobserved metric
        med = np.nanmedian(base, axis=0)
        mad = np.nanmedian(np.abs(base - med), axis=0) * 1.4826
    return med, np.maximum(np.nan_to_num(mad, nan=floor), floor)


def _slog(x: np.ndarray) -> np.ndarray:
    return np.sign(x) * np.log1p(np.abs(x))


def node_features(
    cube: MetricCube,
    kinds: list[str],
    edge_index: np.ndarray,
    onset: int,
    post: int = 3,
    guard: int = 1,
) -> np.ndarray:
    """Feature matrix [n, len(FEATURE_NAMES)] comparing windows [onset, onset+post) to [0, onset-guard)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # unobserved metrics are all-NaN
        return _node_features(cube, kinds, edge_index, onset, post, guard)


def _node_features(
    cube: MetricCube, kinds: list[str], edge_index: np.ndarray, onset: int, post: int, guard: int
) -> np.ndarray:
    n = len(cube.names)
    b_end = max(2, onset - guard)
    cur_sl = slice(onset, min(onset + post, len(cube.times)))
    cols: list[np.ndarray] = []
    for m in METRICS:
        arr = cube.values[m]
        med, scale = _robust(arr[:b_end], _FLOORS[m])
        with np.errstate(all="ignore"):
            cur = np.nanmean(arr[cur_sl], axis=0)
        z = np.nan_to_num((cur - med) / scale, nan=0.0)
        cols.append(_slog(np.clip(z, -50, 200)))
    v = cube.values
    with np.errstate(all="ignore"):
        err_base = np.nanmean(v["err_rate"][:b_end], axis=0)
        err_cur = np.nanmean(v["err_rate"][cur_sl], axis=0)
        cols.append(np.nan_to_num(err_cur - err_base))
        cols.append(
            np.nan_to_num(np.nanmean(v["lat_p95"][cur_sl], 0) - np.nanmedian(v["lat_p95"][:b_end], 0))
        )
        cols.append(
            np.nan_to_num(np.nanmean(v["lat_p50"][cur_sl], 0) - np.nanmedian(v["lat_p50"][:b_end], 0))
        )
        cols.append(np.nan_to_num(np.nanmean(v["req"][cur_sl], 0) - np.nanmedian(v["req"][:b_end], 0)))
        mem_cur = v["mem"][cur_sl]
        slope = (
            (mem_cur[-1] - mem_cur[0]) / max(1, mem_cur.shape[0] - 1) if mem_cur.shape[0] > 1 else np.zeros(n)
        )
        cols.append(_slog(np.nan_to_num(slope / 10.0)))
        cols.append(np.nan_to_num(err_cur))
    dep_lo = max(0, onset - 2)
    cols.append(cube.deploy[dep_lo : cur_sl.stop].any(axis=0).astype(float))
    kinds_arr = np.array(kinds)
    for k in ("gateway", "service", "database"):
        cols.append((kinds_arr == k).astype(float))
    indeg = np.bincount(edge_index[1], minlength=n) if edge_index.size else np.zeros(n)
    outdeg = np.bincount(edge_index[0], minlength=n) if edge_index.size else np.zeros(n)
    cols.append(np.log1p(indeg))
    cols.append(np.log1p(outdeg))
    return np.stack(cols, axis=1).astype(np.float32)


def feature_mask(drop_groups: list[str]) -> np.ndarray:
    drop = {f for g in drop_groups for f in FEATURE_GROUPS[g]}
    return np.array([f not in drop for f in FEATURE_NAMES])
