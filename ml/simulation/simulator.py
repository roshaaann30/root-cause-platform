"""Request-level stochastic simulator of a microservice system under failure.

For every time window the simulator samples individual requests through the call DAG
(leaves first, bootstrapping callee outcomes into callers). This reproduces the phenomena
that make root-cause localization hard:

* errors and latency propagate upstream, so callers of the faulty node also look anomalous;
* client timeouts invert symptoms (a hanging callee shows latency, its caller shows errors);
* retries amplify request volume; graceful fallbacks hide propagation;
* confounders: innocent deployments, noisy-neighbour latency blips, weak faults, traffic drift.

Each episode emits per-service window metrics with exactly the schema produced by live
ingestion (``services.ingestion.aggregate.WINDOW_COLUMNS``) plus a ground-truth label.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ml.simulation.topology import Topology

FAULT_TYPES = [
    "latency",
    "error_burst",
    "db_connection_failure",
    "dependency_timeout",
    "cpu_spike",
    "memory_pressure",
    "faulty_deployment",
    "misconfiguration",
]
MAX_SAMPLES = 300
SIMULATOR_VERSION = "2.0"  # bump on any behaviour change: invalidates cached datasets
EPOCH = pd.Timestamp("2026-01-01T00:00:00Z")


@dataclass
class FaultSpec:
    fault_type: str
    root: int
    start: int
    intensity: float
    variant: str = ""
    aux: int | None = None  # amplify: the flooded callee; cpu/memory: a co-located victim node


@dataclass
class Episode:
    episode_id: str
    topology: Topology
    windows: pd.DataFrame
    fault: FaultSpec | None
    confounders: list[dict[str, Any]] = field(default_factory=list)

    @property
    def root_name(self) -> str | None:
        return self.topology.names[self.fault.root] if self.fault else None


def choose_fault(
    topo: Topology, rng: np.random.Generator, n_windows: int, fault_type: str | None = None
) -> FaultSpec:
    dbs = [i for i, k in enumerate(topo.kinds) if k == "database"]
    services = [i for i, k in enumerate(topo.kinds) if k != "database"]
    ft = fault_type or str(rng.choice(FAULT_TYPES))
    if ft == "db_connection_failure":
        root = int(rng.choice(dbs))
    elif ft in ("faulty_deployment", "misconfiguration", "memory_pressure", "cpu_spike"):
        root = int(rng.choice(services))
    else:
        root = int(rng.integers(topo.n))
    intensity = float(rng.beta(2.0, 2.0) * 0.9 + 0.1)  # 0.1..1.0, some weak faults
    variant, aux = "", None
    if ft == "misconfiguration":
        variant = str(rng.choice(["pool", "flag"]))
    callees = [e.dst for e in topo.callees(root)]
    if ft in ("faulty_deployment", "misconfiguration") and callees and rng.random() < 0.35:
        # e.g. an N+1 query bug or a disabled cache: the root floods one dependency, which then
        # degrades under load - the *callee* looks like the origin.
        variant, aux = "amplify", int(rng.choice(callees))
    if ft in ("cpu_spike", "memory_pressure") and rng.random() < 0.35:
        others = [v for v in range(topo.n) if v != root]
        variant, aux = "co_located", int(rng.choice(others))  # shares a host with the root
    start = int(rng.integers(int(n_windows * 0.55), int(n_windows * 0.75)))
    return FaultSpec(ft, root, start, intensity, variant, aux)


def _effects(fault: FaultSpec | None, t: int, n: int, n_windows: int) -> dict[str, Any]:
    eff: dict[str, Any] = {
        "lat_mult": np.ones(n),
        "lat_add_p": np.zeros(n),
        "lat_add_ms": np.zeros(n),
        "hang_p": np.zeros(n),
        "err_add": np.zeros(n),
        "cpu_extra": np.zeros(n),
        "mem_extra": np.zeros(n),
        "call_mult": {},
    }
    if fault is None or t < fault.start:
        return eff
    r, s = fault.root, fault.intensity
    progress = (t - fault.start + 1) / max(1, n_windows - fault.start)
    ft = fault.fault_type
    if ft == "latency":
        eff["lat_add_p"][r] = 0.4 + 0.6 * s
        eff["lat_add_ms"][r] = 40 + 650 * s
    elif ft == "error_burst":
        eff["err_add"][r] = 0.02 + 0.5 * s
    elif ft == "db_connection_failure":
        eff["err_add"][r] = 0.05 + 0.8 * s
        eff["lat_add_p"][r] = eff["err_add"][r]
        eff["lat_add_ms"][r] = 150
    elif ft == "dependency_timeout":
        eff["hang_p"][r] = 0.08 + 0.6 * s
    elif ft == "cpu_spike":
        eff["lat_mult"][r] = 1.3 + 4.0 * s
        eff["cpu_extra"][r] = 30 + 60 * s
    elif ft == "memory_pressure":
        eff["mem_extra"][r] = (150 + 1500 * s) * progress
        eff["lat_mult"][r] = 1 + 3.5 * s * progress**2
        if progress > 0.7 and s > 0.5:
            eff["err_add"][r] = 0.05 + 0.2 * (s - 0.5)  # OOM-kill restarts
    if fault.variant == "co_located" and fault.aux is not None:
        eff["lat_mult"][fault.aux] *= 1 + 1.5 * s
        eff["cpu_extra"][fault.aux] += 12 * s
    if fault.variant == "amplify" and fault.aux is not None:
        eff["call_mult"][(r, fault.aux)] = 2.5 + 8 * s
        eff["lat_mult"][r] *= 1 + 0.2 * s
    elif ft == "faulty_deployment":
        eff["err_add"][r] = 0.02 + 0.45 * s
        eff["lat_mult"][r] = 1 + 0.4 * s
    elif ft == "misconfiguration":
        if fault.variant == "pool":
            eff["lat_mult"][r] = 1.5 + 5 * s
            eff["err_add"][r] = 0.01 + 0.15 * s
        else:
            eff["err_add"][r] = 0.03 + 0.4 * s
    return eff


def simulate_episode(
    topo: Topology,
    rng: np.random.Generator,
    fault: FaultSpec | None,
    episode_id: str,
    n_windows: int = 30,
    window_s: int = 5,
    confounders: bool = True,
) -> Episode:
    n = topo.n
    order = topo.topo_order()
    rev = order[::-1]
    out_edges = {v: topo.callees(v) for v in range(n)}
    base_cpu = rng.uniform(5, 30, n)
    base_mem = rng.uniform(150, 700, n)
    phase = rng.uniform(0, 60)

    deploy = np.zeros((n_windows, n), dtype=bool)
    blips: list[tuple[int, int, float]] = []
    conf_log: list[dict[str, Any]] = []
    if fault and fault.fault_type in ("faulty_deployment", "misconfiguration"):
        deploy[fault.start, fault.root] = True
    if confounders:
        innocent = [v for v in range(n) if not fault or v != fault.root]
        if rng.random() < 0.4:  # unrelated deployment near the incident
            v = int(rng.choice(innocent))
            anchor = fault.start if fault else n_windows // 2
            t = int(np.clip(anchor + rng.integers(-4, 3), 1, n_windows - 1))
            deploy[t, v] = True
            conf_log.append({"type": "innocent_deploy", "node": topo.names[v], "window": t})
        if rng.random() < 0.35:  # noisy neighbour latency blip
            v = int(rng.choice(innocent))
            t0 = int(rng.integers(2, n_windows - 1))
            blips += [
                (t, v, float(rng.uniform(1.5, 3.5)))
                for t in range(t0, min(n_windows, t0 + int(rng.integers(1, 4))))
            ]
            conf_log.append({"type": "latency_blip", "node": topo.names[v], "window": t0})

    # partial observability: databases and some services export no host metrics
    res_observed = np.array([k != "database" for k in topo.kinds]) & (rng.random(n) > 0.15)

    def expected_volumes(rate: float, call_mult: dict) -> np.ndarray:
        vol = np.zeros(n)
        for v in order:
            if topo.kinds[v] == "gateway":
                vol[v] += rate / max(1, sum(k == "gateway" for k in topo.kinds))
            for e in out_edges[v]:
                vol[e.dst] += (
                    vol[v]
                    * e.call_prob
                    * call_mult.get((v, e.dst), 1.0)
                    * (1 + e.retries * min(prev_err[e.dst], 0.9))
                )
        return vol

    prev_err = np.zeros(n)
    base_vol = np.maximum(expected_volumes(topo.entry_rps * window_s, {}), 1.0)
    rows: list[dict[str, Any]] = []
    for t in range(n_windows):
        eff = _effects(fault, t, n, n_windows)
        for bt, bv, mult in blips:
            if bt == t:
                eff["lat_mult"][bv] *= mult
        rate = (
            topo.entry_rps
            * window_s
            * (1 + 0.12 * np.sin(2 * np.pi * (t + phase) / 60))
            * rng.lognormal(0, 0.05)
        )

        # forward pass: request volumes (retries and call floods amplify traffic)
        vol = rng.poisson(np.maximum(expected_volumes(rate, eff["call_mult"]), 1)).astype(float)
        # queueing: nodes pushed past their usual load slow down and eventually shed requests
        load = vol / base_vol
        eff["lat_mult"] = eff["lat_mult"] * np.minimum(12.0, 1 + 0.6 * np.clip(load - 1.3, 0, None) ** 1.2)
        eff["err_add"] = eff["err_add"] + np.clip(0.08 * (load - 3.0), 0, 0.5)

        lat: dict[int, np.ndarray] = {}
        err: dict[int, np.ndarray] = {}
        for v in rev:
            m = int(min(MAX_SAMPLES, max(5, vol[v])))
            own = rng.lognormal(
                np.log(topo.self_latency_ms[v] * eff["lat_mult"][v]), topo.latency_sigma[v], m
            )
            slow = rng.random(m) < eff["lat_add_p"][v]
            own = own + slow * eff["lat_add_ms"][v] * rng.uniform(0.8, 1.2, m)
            e_v = rng.random(m) < np.clip(topo.base_error[v] + eff["err_add"][v], 0, 0.97)
            hang = rng.random(m) < eff["hang_p"][v]
            down = np.zeros(m)
            for e in out_edges[v]:
                mult = eff["call_mult"].get((v, e.dst), 1.0)
                n_calls = rng.poisson(e.call_prob * mult, m) if mult > 1 else (rng.random(m) < e.call_prob)
                called = n_calls > 0
                idx = rng.integers(0, len(lat[e.dst]), m)
                cl, ce = lat[e.dst][idx].copy(), err[e.dst][idx].copy()
                timed_out = cl > e.timeout_ms
                cl[timed_out] = e.timeout_ms
                ce |= timed_out
                for _ in range(e.retries):
                    retry = called & ce
                    if not retry.any():
                        break
                    idx2 = rng.integers(0, len(lat[e.dst]), m)
                    cl2, ce2 = lat[e.dst][idx2].copy(), err[e.dst][idx2].copy()
                    to2 = cl2 > e.timeout_ms
                    cl2[to2] = e.timeout_ms
                    ce2 |= to2
                    cl = np.where(retry, cl + cl2 + 20.0, cl)
                    ce = np.where(retry, ce2, ce)
                handled = ce & (rng.random(m) < e.fallback_p)
                ce = ce & ~handled
                cl = cl + handled * 2.0
                e_v |= called & ce
                contrib = n_calls * cl
                down = np.maximum(down, contrib) if topo.parallel[v] else down + contrib
            total = own + down
            total[hang] = rng.uniform(4000, 6000, int(hang.sum()))
            lat[v], err[v] = total, e_v

        for v in range(n):
            err_rate = float(err[v].mean())
            prev_err[v] = err_rate
            cpu = base_cpu[v] * load[v] ** 0.7 + eff["cpu_extra"][v] + rng.normal(0, 2)
            mem = base_mem[v] + eff["mem_extra"][v] + rng.normal(0, 5)
            p50, p95, p99 = np.percentile(lat[v], [50, 95, 99])
            rows.append(
                {
                    "service": topo.names[v],
                    "window_start": EPOCH + pd.Timedelta(seconds=t * window_s),
                    "request_count": int(vol[v]),
                    "error_count": int(round(err_rate * vol[v])),
                    "latency_mean_ms": float(lat[v].mean()),
                    "latency_p50_ms": float(p50),
                    "latency_p95_ms": float(p95),
                    "latency_p99_ms": float(p99),
                    "cpu_percent": float(np.clip(cpu, 0, 100)) if res_observed[v] else np.nan,
                    "memory_mb": float(mem) if res_observed[v] else np.nan,
                    "deploy_event": bool(deploy[t, v]),
                }
            )
    return Episode(episode_id, topo, pd.DataFrame(rows), fault, conf_log)
