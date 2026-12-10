"""Aggregate raw spans / process samples into per-service fixed-width metric windows.

The output schema (``WINDOW_COLUMNS``) is shared with the simulator in ``ml/simulation`` so
detectors and localization models consume identical features for live and synthetic data.
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd

WINDOW_COLUMNS = [
    "service",
    "window_start",
    "request_count",
    "error_count",
    "latency_mean_ms",
    "latency_p50_ms",
    "latency_p95_ms",
    "latency_p99_ms",
    "cpu_percent",
    "memory_mb",
    "deploy_event",
]


def _floor(ts: pd.Series, seconds: int) -> pd.Series:
    return ts.dt.floor(f"{seconds}s")


def windows_from_spans(
    spans: pd.DataFrame,
    proc: pd.DataFrame | None,
    deploys: list[tuple[str, datetime]],
    databases: set[str],
    window_seconds: int,
) -> pd.DataFrame:
    """spans: columns service, kind, peer_service, start_time, duration_ms, status_code."""
    if spans.empty:
        return pd.DataFrame(columns=WINDOW_COLUMNS)
    spans = spans.copy()
    spans["window_start"] = _floor(pd.to_datetime(spans["start_time"], utc=True), window_seconds)
    server = spans[spans["kind"] == "SERVER"].assign(node=lambda d: d["service"])
    db = spans[(spans["kind"] == "CLIENT") & spans["peer_service"].isin(databases)].assign(
        node=lambda d: d["peer_service"]
    )
    calls = pd.concat([server, db], ignore_index=True)
    calls["is_error"] = calls["status_code"] == "ERROR"
    # the first and last windows of a capture are partial (traffic ramp-up / cut-off)
    first, last = calls["window_start"].min(), calls["window_start"].max()
    if last > first + pd.Timedelta(seconds=2 * window_seconds):
        calls = calls[(calls["window_start"] > first) & (calls["window_start"] < last)]

    grouped = calls.groupby(["node", "window_start"])
    out = (
        grouped.agg(
            request_count=("duration_ms", "size"),
            error_count=("is_error", "sum"),
            latency_mean_ms=("duration_ms", "mean"),
            latency_p50_ms=("duration_ms", lambda s: float(np.percentile(s, 50))),
            latency_p95_ms=("duration_ms", lambda s: float(np.percentile(s, 95))),
            latency_p99_ms=("duration_ms", lambda s: float(np.percentile(s, 99))),
        )
        .reset_index()
        .rename(columns={"node": "service"})
    )

    # complete the grid so silent windows are explicit zeros rather than missing rows
    all_windows = pd.date_range(
        out["window_start"].min(), out["window_start"].max(), freq=f"{window_seconds}s"
    )
    grid = pd.MultiIndex.from_product(
        [sorted(out["service"].unique()), all_windows], names=["service", "window_start"]
    )
    out = out.set_index(["service", "window_start"]).reindex(grid).reset_index()
    out[["request_count", "error_count"]] = out[["request_count", "error_count"]].fillna(0).astype(int)
    lat_cols = ["latency_mean_ms", "latency_p50_ms", "latency_p95_ms", "latency_p99_ms"]
    out[lat_cols] = out.groupby("service")[lat_cols].ffill().fillna(0.0)

    if proc is not None and not proc.empty:
        p = proc.copy()
        p["window_start"] = _floor(pd.to_datetime(p["ts"], utc=True), window_seconds)
        pm = (
            p.groupby(["service", "window_start"])
            .agg(cpu_percent=("cpu_percent", "mean"), memory_mb=("rss_mb", "max"))
            .reset_index()
        )
        out = out.merge(pm, on=["service", "window_start"], how="left")
    else:
        out["cpu_percent"] = np.nan
        out["memory_mb"] = np.nan

    out["deploy_event"] = False
    for service, when in deploys:
        w = pd.Timestamp(when).floor(f"{window_seconds}s")
        out.loc[(out["service"] == service) & (out["window_start"] == w), "deploy_event"] = True
    return out[WINDOW_COLUMNS].sort_values(["service", "window_start"]).reset_index(drop=True)


def dependencies_from_spans(spans: pd.DataFrame) -> pd.DataFrame:
    client = spans[(spans["kind"] == "CLIENT") & spans["peer_service"].notna()]
    return (
        client.groupby(["service", "peer_service"])
        .size()
        .reset_index(name="call_count")
        .rename(columns={"service": "source", "peer_service": "target"})
    )
