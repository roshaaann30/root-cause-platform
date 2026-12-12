"""Adapter from the public RCAEval benchmark (Pham et al., WWW'25) to this project's ``service_windows``.

RCAEval case layout (https://github.com/phamquiluan/RCAEval): one directory per failure case named
``{benchmark}_{service}_{fault}_{instance}`` (e.g. ``re2ob_checkoutservice_cpu_1``) holding
``metrics.json`` (or ``metrics.parquet``; a legacy ``*.csv`` wide table is also accepted) and
``inject_time.txt`` (unix seconds). Metrics are one column per ``{service}_{metric}``, sampled per second.

Mapping to ``service_windows`` (one row per service per window, default 5 s like the live platform):

| RCAEval column        | service_windows field  | how                                                       |
|-----------------------|------------------------|-----------------------------------------------------------|
| ``_workload`` (req/s) | ``request_count``      | sum over the window                                       |
| ``_error`` (err/s)    | ``error_count``        | sum over the window (0 where the column is absent)        |
| ``_latency-50`` (s)   | ``latency_p50_ms``, ``latency_mean_ms`` | mean over the window x 1000 (mean: proxy) |
| ``_latency-90`` (s)   | ``latency_p95_ms``, ``latency_p99_ms``  | mean over the window x 1000 (p90 as proxy)|
| ``_cpu`` (% of a core)| ``cpu_percent``        | mean                                                      |
| ``_mem`` (bytes)      | ``memory_mb``          | mean / 2**20                                              |

Assumptions to be aware of when reading results: RCAEval has no p95/p99 (p90 stands in), ``_error`` is
read as a per-second count (its unit is not documented), and some cases lack latency or error columns
for some services (those features are then NaN, as the models already handle). No deployment events.

Topology: RCAEval ships no call graph. For Online Boutique the public architecture diagram gives one
(``TOPOLOGIES``); for Sock Shop and Train Ticket the adapter uses no edges, which removes the graph
features the localization models rely on. This is a real gap between simulator and public data.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

# Online Boutique (GoogleCloudPlatform/microservices-demo architecture diagram), caller -> callee
TOPOLOGIES: dict[str, list[tuple[str, str]]] = {
    "ob": [
        ("frontend", "adservice"),
        ("frontend", "cartservice"),
        ("frontend", "checkoutservice"),
        ("frontend", "currencyservice"),
        ("frontend", "productcatalogservice"),
        ("frontend", "recommendationservice"),
        ("frontend", "shippingservice"),
        ("checkoutservice", "cartservice"),
        ("checkoutservice", "currencyservice"),
        ("checkoutservice", "emailservice"),
        ("checkoutservice", "paymentservice"),
        ("checkoutservice", "productcatalogservice"),
        ("checkoutservice", "shippingservice"),
        ("recommendationservice", "productcatalogservice"),
        ("cartservice", "redis"),
    ]
}
GATEWAYS = {"frontend", "front-end", "ts-ui-dashboard"}
DATABASES = {"redis", "mongodb", "mysql", "carts-db", "orders-db", "user-db", "catalogue-db"}
IGNORED = {"frontend-external", "istio-ingressgateway", "time"}


@dataclass
class Case:
    name: str
    system: str  # ob | ss | tt (from the benchmark prefix), or "unknown"
    root_cause: str | None
    fault: str | None
    inject_time: int | None
    metrics: pd.DataFrame


def parse_name(name: str) -> tuple[str, str | None, str | None]:
    """``re2ob_checkoutservice_cpu_1`` -> ("ob", "checkoutservice", "cpu")."""
    parts = name.split("_")
    if len(parts) < 4:
        return "unknown", None, None
    bench, service, fault = parts[0], "_".join(parts[1:-2]), parts[-2]
    system = bench[3:] if bench[:2] == "re" and len(bench) > 3 else "unknown"
    return system, service, fault


def read_case(path: Path) -> Case:
    if path.is_file():  # a bare wide CSV (the repo's legacy sample)
        return Case(path.stem, "unknown", None, None, None, pd.read_csv(path))
    if (path / "metrics.parquet").exists():
        df = pd.read_parquet(path / "metrics.parquet")
    elif (path / "metrics.json").exists():
        raw = {k: v for k, v in json.loads((path / "metrics.json").read_text()).items() if v}
        times = sorted({int(p[0]) for v in raw.values() for p in v})
        df = pd.DataFrame({"time": times}).set_index("time")
        for k, v in raw.items():
            s = pd.Series({int(t): x for t, x in v if x is not None}, dtype=float)
            df[k] = s
        df = df.reset_index()
    else:
        raise FileNotFoundError(f"no metrics in {path}")
    inject = (
        int(float((path / "inject_time.txt").read_text().strip()))
        if (path / "inject_time.txt").exists()
        else None
    )
    system, root, fault = parse_name(path.name)
    return Case(path.name, system, root, fault, inject, df)


def services_of(df: pd.DataFrame) -> list[str]:
    return sorted({c.rsplit("_", 1)[0] for c in df.columns if "_" in c} - IGNORED)


# Mapping variants for the pre-registered sensitivity analysis (docs/SENSITIVITY_PROTOCOL.md).
VARIANTS = ("baseline", "p50_tails", "error_as_fraction", "no_errors", "no_graph")
VARIANT = "baseline"


def to_service_windows(df: pd.DataFrame, window_s: int = 5, variant: str | None = None) -> pd.DataFrame:
    """Wide per-second RCAEval metrics -> the long ``load_windows`` frame the detectors/models consume."""
    variant = variant or VARIANT
    if variant not in VARIANTS:
        raise ValueError(f"unknown mapping variant {variant!r}")
    t = pd.to_numeric(df["time"])
    bucket = (t // window_s) * window_s
    rows = []
    for svc in services_of(df):

        def col(m: str, svc: str = svc) -> pd.Series:
            c = f"{svc}_{m}"
            return (
                pd.to_numeric(df[c], errors="coerce")
                if c in df.columns
                else pd.Series(np.nan, index=df.index)
            )

        req = col("workload")
        err = col("error")
        if variant == "error_as_fraction":  # read _error as a fraction of requests, not a count per second
            err = err * req
        elif variant == "no_errors":
            err = pd.Series(np.nan, index=df.index)
        p50 = col("latency-50") * 1000.0
        tail = p50 if variant == "p50_tails" else col("latency-90") * 1000.0
        g = pd.DataFrame(
            {
                "b": bucket,
                "req": req,
                "err": err,
                "p50": p50,
                "p90": tail,
                "cpu": col("cpu"),
                "mem": col("mem") / 2**20,
            }
        ).groupby("b")
        agg = pd.DataFrame(
            {
                "request_count": g["req"].sum(min_count=1).fillna(0).round().astype(int),
                "error_count": g["err"].sum(min_count=1).fillna(0).round().astype(int),
                "latency_p50_ms": g["p50"].mean(),
                "latency_p95_ms": g["p90"].mean(),
                "cpu_percent": g["cpu"].mean(),
                "memory_mb": g["mem"].mean(),
            }
        )
        agg["latency_mean_ms"] = agg["latency_p50_ms"]
        agg["latency_p99_ms"] = agg["latency_p95_ms"]
        agg["service"] = svc
        agg["deploy_event"] = False
        agg["window_start"] = [datetime.fromtimestamp(int(b), UTC) for b in agg.index]
        rows.append(agg.reset_index(drop=True))
    out = pd.concat(rows, ignore_index=True)
    out["window_start"] = pd.to_datetime(out["window_start"], utc=True)
    # requests can be 0 for services without a workload series; keep error_count <= request_count
    out["error_count"] = np.minimum(out["error_count"], out["request_count"])
    return out


def graph_for(system: str, names: list[str], variant: str | None = None) -> tuple[list[str], np.ndarray]:
    kinds = ["gateway" if n in GATEWAYS else "database" if n in DATABASES else "service" for n in names]
    idx = {n: i for i, n in enumerate(names)}
    topo = [] if (variant or VARIANT) == "no_graph" else TOPOLOGIES.get(system, [])
    edges = [(idx[a], idx[b]) for a, b in topo if a in idx and b in idx]
    ei = np.array(edges, dtype=np.int64).T if edges else np.zeros((2, 0), dtype=np.int64)
    return kinds, ei
