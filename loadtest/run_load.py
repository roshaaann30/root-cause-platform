"""Platform load test at 10 / 50 / 200 services.

    python -m loadtest.run_load --services 10 50 200 --out loadtest/results

Each size N runs against real components on one machine: PostgreSQL (partitioned telemetry tables),
ingestion's bulk-insert path, detection + GNN localization, multi-process `rcp worker`s on the durable
job queue, and the authenticated API under uvicorn. Telemetry is synthesized from the ml.simulation
topology generator (N services, one injected fault) because the demo application has only 5 services.

Phases per N:
  1 ingest      span/log rows/s through the partitioned tables (200 spans + 40 logs per service-minute)
  2 detect      wall time of detect() (detectors + localization over the N-node graph)
  3 queue       M investigations drained by W worker processes: throughput, job latency, queue depth,
                worker utilization; one worker is SIGKILLed mid-run and recovery time is measured
  4 api         normal (fixed rate), sustained (higher fixed rate, longer), burst (closed loop, high
                concurrency), and api-under-db-pressure (concurrent heavy scans)
Resources are sampled every 0.5 s with psutil (API, workers, PostgreSQL, whole system).
Nothing here is extrapolated: every number in results.json was measured in this run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import secrets
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import psutil
from sqlalchemy import func, insert, select, text

from rcp.config import REPO_ROOT, get_settings
from rcp.db import SessionLocal, session_scope
from rcp.models import Dependency, Incident, Job, LogRecord, Service, ServiceWindow, Span, User
from rcp.security import create_user, issue_token

SPANS_PER_SVC_MIN = 200
LOGS_PER_SVC_MIN = 40


# ------------------------------------------------------------------------- sampling --
class Sampler(threading.Thread):
    def __init__(self, groups: dict[str, Callable[[], list[int]]], period: float = 0.5) -> None:
        super().__init__(daemon=True)
        self.groups, self.period = groups, period
        self.samples: list[dict[str, Any]] = []
        self.stop = threading.Event()
        self.extra: dict[str, Callable[[], Any]] = {}

    def run(self) -> None:
        procs: dict[int, psutil.Process] = {}
        psutil.cpu_percent(None)
        while not self.stop.wait(self.period):
            row: dict[str, Any] = {
                "t": time.time(),
                "system_cpu": psutil.cpu_percent(None),
                "system_mem_mb": psutil.virtual_memory().used / 1e6,
            }
            for name, pids_fn in self.groups.items():
                cpu = rss = 0.0
                try:
                    pids = pids_fn()
                except psutil.Error:  # e.g. the API process of a previous size already exited
                    pids = []
                for pid in pids:
                    try:
                        p = procs.setdefault(pid, psutil.Process(pid))
                        cpu += p.cpu_percent(None)
                        rss += p.memory_info().rss / 1e6
                    except psutil.Error:
                        procs.pop(pid, None)
                row[f"{name}_cpu"], row[f"{name}_rss_mb"] = cpu, rss
            for name, fn in self.extra.items():
                try:
                    row[name] = fn()
                except Exception:  # noqa: BLE001
                    row[name] = None
            self.samples.append(row)


def postgres_pids() -> list[int]:
    return [p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").startswith("postgres")]


def summarize_samples(rows: list[dict], t0: float, t1: float) -> dict[str, Any]:
    sel = [r for r in rows if t0 <= r["t"] <= t1]
    if not sel:
        return {}
    out = {}
    for k in sel[0]:
        if k == "t":
            continue
        vals = [r[k] for r in sel if isinstance(r.get(k), int | float)]
        if vals:
            out[k] = {"mean": round(statistics.fmean(vals), 1), "max": round(max(vals), 1)}
    return out


def pct(xs: list[float], q: float) -> float | None:
    return round(float(np.percentile(xs, q)), 2) if xs else None


# ------------------------------------------------------------------------- seeding --
def seed_telemetry(n: int, minutes: int, seed: int) -> dict[str, Any]:
    """N-service topology + metric windows (simulator, one fault) + synthetic spans/logs."""
    from ml.simulation.simulator import choose_fault, simulate_episode
    from ml.simulation.topology import generate_topology
    from rcp.partitions import ensure_partitions
    from services.ingestion.pipeline import _insert_ignore, wipe_evidence

    rng = np.random.default_rng(seed)
    topo = generate_topology(rng, n, f"load-{n}")
    n_windows = minutes * 12
    fault = choose_fault(topo, rng, n_windows, "error_burst")
    fault.intensity = 0.9
    ep = simulate_episode(topo, rng, fault, "load", n_windows=n_windows, confounders=False)
    windows = ep.windows
    t_start = windows["window_start"].min().to_pydatetime()
    with session_scope() as s:
        wipe_evidence(s, actor="loadtest")
    with session_scope() as s:
        for name, kind in zip(topo.names, topo.kinds, strict=True):
            s.add(Service(name=name, kind=kind))
        for e in topo.edges:
            s.add(Dependency(source=topo.names[e.src], target=topo.names[e.dst], call_count=100))
        rows = []
        for r in windows.to_dict("records"):
            r["window_start"] = r["window_start"].to_pydatetime()
            r["window_seconds"] = 5
            for k in ("cpu_percent", "memory_mb"):
                r[k] = None if r[k] != r[k] else r[k]
            rows.append(r)
        s.execute(insert(ServiceWindow), rows)
    # spans/logs through the same bulk path as ingestion (partitioned tables on PostgreSQL)
    total_spans = n * minutes * SPANS_PER_SVC_MIN
    total_logs = n * minutes * LOGS_PER_SVC_MIN
    t0 = time.perf_counter()
    span_rows, log_rows = [], []
    for i in range(total_spans):
        svc = topo.names[i % n]
        st = t_start + timedelta(milliseconds=int(rng.integers(0, minutes * 60_000)))
        span_rows.append(
            {
                "span_id": secrets.token_hex(8),
                "trace_id": secrets.token_hex(16),
                "parent_span_id": None,
                "service": svc,
                "name": "GET /x",
                "kind": "SERVER",
                "start_time": st,
                "end_time": st + timedelta(milliseconds=12),
                "duration_ms": 12.0,
                "status_code": "OK",
                "http_status": 200,
                "peer_service": None,
                "attributes": {},
            }
        )
    for i in range(total_logs):
        log_rows.append(
            {
                "ts": t_start + timedelta(milliseconds=int(rng.integers(0, minutes * 60_000))),
                "service": topo.names[i % n],
                "level": "INFO",
                "message": "request handled",
                "attributes": {},
                "raw": False,
            }
        )
    gen_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    with session_scope() as s:
        ensure_partitions(s, t_start.date(), (t_start + timedelta(minutes=minutes)).date())
        pg = s.get_bind().dialect.name == "postgresql"
        _insert_ignore(s, Span, span_rows, ["span_id", "start_time"] if pg else ["span_id"])
        for i in range(0, len(log_rows), 2000):
            s.execute(insert(LogRecord), log_rows[i : i + 2000])
    ingest_s = time.perf_counter() - t0
    return {
        "services": n,
        "edges": len(topo.edges),
        "windows": len(windows),
        "spans": total_spans,
        "logs": total_logs,
        "generate_s": round(gen_s, 2),
        "ingest_s": round(ingest_s, 2),
        "ingest_rows_per_s": round((total_spans + total_logs) / ingest_s),
        "root": ep.root_name,
    }


def run_detection() -> dict[str, Any]:
    from services.detection.service import detect

    t0 = time.perf_counter()
    with session_scope() as s:
        incs = detect(s)
        ids = [i.id for i in incs]
    return {"detect_s": round(time.perf_counter() - t0, 3), "incidents_opened": len(ids), "incident_ids": ids}


# --------------------------------------------------------------------------- queue --
def spawn_worker(lease: float) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "rcp.cli",
            "worker",
            "--kinds",
            "investigation",
            "--lease",
            str(lease),
            "--poll",
            "0.2",
        ],
        cwd=REPO_ROOT,
        env={**os.environ},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_queue(m: int, n_workers: int, sampler: Sampler, kill_one: bool) -> dict[str, Any]:
    from rcp import jobs
    from services.investigation.agent import start_investigation

    with session_scope() as s:
        base_inc = s.scalars(select(Incident).order_by(Incident.id)).first()
        assert base_inc is not None, "detection opened no incident"
        affected, started = base_inc.affected_services, base_inc.started_at
        ids = []
        for i in range(m):
            inc = Incident(
                title=f"load {i}", started_at=started, affected_services=affected, summary={}, severity="high"
            )
            s.add(inc)
            s.flush()
            inv = start_investigation(s, inc.id, commit=False)
            jobs.enqueue(s, "investigation", {"investigation_id": inv.id}, idempotency_key=f"load:{inc.id}")
            ids.append(inv.id)
    t0 = time.time()
    lease = 6.0
    workers = [spawn_worker(lease) for _ in range(n_workers)]
    pids = {w.pid for w in workers}
    sampler.groups["workers"] = lambda: [p for p in pids if psutil.pid_exists(p)]
    killed_at, killed_job = None, None
    depth: list[tuple[float, int]] = []
    try:
        while True:
            with SessionLocal() as s:
                d = jobs.queue_depth(s)
                active = d.get("queued", 0) + d.get("running", 0) + d.get("retrying", 0)
                depth.append((round(time.time() - t0, 2), active))
                if kill_one and killed_at is None and d.get("running", 0) >= 1 and time.time() - t0 > 2:
                    running = s.scalars(
                        select(Job).where(Job.status == "running", Job.kind == "investigation")
                    ).first()
                    if running is not None and running.lease_owner:
                        victim_pid = int(running.lease_owner.split(":")[1])
                        if victim_pid in pids:
                            os.kill(victim_pid, signal.SIGKILL)
                            killed_at, killed_job = time.time(), running.id
                            replacement = spawn_worker(lease)
                            pids.add(replacement.pid)
                            workers.append(replacement)
                if active == 0:
                    break
                if d.get(
                    "retrying", 0
                ):  # skip backoff waits so the measurement reflects recovery, not policy
                    s.execute(text("UPDATE jobs SET run_after = now() WHERE status = 'retrying'"))
                    s.commit()
            if time.time() - t0 > 900:
                raise TimeoutError("queue did not drain in 15 minutes")
            time.sleep(0.25)
    finally:
        for w in workers:
            if w.poll() is None:
                w.send_signal(signal.SIGTERM)
        for w in workers:
            try:
                w.wait(20)
            except subprocess.TimeoutExpired:
                w.kill()
    wall = time.time() - t0
    with SessionLocal() as s:
        rows = s.scalars(
            select(Job).where(Job.kind == "investigation", Job.idempotency_key.like("load:%"))
        ).all()
        lat = [(j.finished_at - j.created_at).total_seconds() for j in rows if j.finished_at]
        busy = [float((j.result or {}).get("seconds", 0)) for j in rows if j.status == "completed"]
        recovered = next((j for j in rows if j.id == killed_job), None)
        statuses = {st: sum(j.status == st for j in rows) for st in ("completed", "failed")}
    return {
        "investigations": m,
        "workers": n_workers,
        "wall_s": round(wall, 2),
        "throughput_per_min": round(statuses["completed"] / wall * 60, 2),
        **statuses,
        "job_latency_s": {
            "p50": pct(lat, 50),
            "p95": pct(lat, 95),
            "p99": pct(lat, 99),
            "max": pct(lat, 100),
        },
        "worker_utilization": round(sum(busy) / (wall * n_workers), 3),
        "max_queue_depth": max(d for _, d in depth),
        "queue_depth_series": depth[::4],
        "worker_kill": None
        if killed_at is None
        else {
            "job_id": killed_job,
            "recovered_after_s": round((recovered.finished_at.timestamp() - killed_at), 2)
            if recovered and recovered.finished_at
            else None,
            "attempts": recovered.attempts if recovered else None,
            "lease_s": lease,
        },
    }


# ----------------------------------------------------------------------------- api --
def start_api(port: int) -> subprocess.Popen:
    p = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "services.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
            "--workers",
            "2",
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "RCP_EMBEDDED_WORKER": "false"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=1).status_code == 200:
                return p
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    p.kill()
    raise RuntimeError("API did not start")


def api_token() -> str:
    with session_scope() as s:
        u = s.scalar(select(User).where(User.username == "loadtest"))
        if u is None:
            u = create_user(s, "loadtest", secrets.token_urlsafe(24), "viewer")
        tok, _ = issue_token(s, u, timedelta(hours=2), label="loadtest")
        return tok


async def drive(
    base: str, token: str, paths: list[str], *, rate: float | None, concurrency: int, seconds: float
) -> dict[str, Any]:
    """Open-loop at `rate` req/s (if given) or closed-loop with `concurrency` clients."""
    lat: list[float] = []
    errors = 0
    sent = 0
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30, limits=limits
    ) as c:
        rng = np.random.default_rng(0)

        async def one():
            nonlocal errors, sent
            sent += 1
            t = time.perf_counter()
            try:
                r = await c.get(paths[int(rng.integers(len(paths)))])
                if r.status_code >= 500 or r.status_code == 429:
                    errors += 1
            except httpx.HTTPError:
                errors += 1
            lat.append((time.perf_counter() - t) * 1000)

        start = time.perf_counter()
        if rate:
            tasks, k = [], 0
            while (el := time.perf_counter() - start) < seconds:
                if k / rate > el:
                    await asyncio.sleep(k / rate - el)
                tasks.append(asyncio.create_task(one()))
                k += 1
            await asyncio.gather(*tasks)
        else:

            async def loop():
                while time.perf_counter() - start < seconds:
                    await one()

            await asyncio.gather(*(loop() for _ in range(concurrency)))
        dur = time.perf_counter() - start
    return {
        "requests": sent,
        "duration_s": round(dur, 2),
        "rps": round(sent / dur, 1),
        "error_rate": round(errors / max(1, sent), 4),
        "p50_ms": pct(lat, 50),
        "p95_ms": pct(lat, 95),
        "p99_ms": pct(lat, 99),
        "max_ms": pct(lat, 100),
    }


def db_pressure(stop: threading.Event) -> None:
    with SessionLocal() as s:
        while not stop.is_set():
            s.execute(text("SELECT service, count(*), avg(duration_ms) FROM spans GROUP BY service"))
            s.execute(text("SELECT count(*) FROM logs WHERE message ILIKE '%handled%'"))
            s.rollback()


def run_api(port: int, sampler: Sampler, inc_id: int, quick: bool) -> dict[str, Any]:
    api = start_api(port)
    sampler.groups["api"] = lambda: [
        api.pid,
        *[c.pid for c in psutil.Process(api.pid).children(recursive=True)],
    ]
    tok = api_token()
    paths = [
        "/api/incidents",
        "/api/overview",
        "/api/graph",
        f"/api/incidents/{inc_id}",
        "/api/jobs",
        "/api/investigations",
    ]
    base = f"http://127.0.0.1:{port}"
    scale = 0.25 if quick else 1.0
    out: dict[str, Any] = {}
    phases: dict[str, dict[str, Any]] = {
        "normal": {"rate": 10, "concurrency": 50, "seconds": 30 * scale},
        "sustained": {"rate": 30, "concurrency": 100, "seconds": 90 * scale},
        "burst": {"rate": None, "concurrency": 64, "seconds": 15 * scale},
    }
    try:
        for name, kw in phases.items():
            t0 = time.time()
            out[name] = asyncio.run(drive(base, tok, paths, **kw))
            out[name]["resources"] = summarize_samples(sampler.samples, t0, time.time())
            print(
                f"    api {name:10s} {out[name]['rps']:6.1f} rps p50={out[name]['p50_ms']}ms "
                f"p95={out[name]['p95_ms']}ms p99={out[name]['p99_ms']}ms err={out[name]['error_rate']}",
                flush=True,
            )
        stop = threading.Event()
        hogs = [threading.Thread(target=db_pressure, args=(stop,), daemon=True) for _ in range(4)]
        for h in hogs:
            h.start()
        t0 = time.time()
        out["under_db_pressure"] = asyncio.run(
            drive(base, tok, paths, rate=10, concurrency=50, seconds=30 * scale)
        )
        out["under_db_pressure"]["resources"] = summarize_samples(sampler.samples, t0, time.time())
        stop.set()
        for h in hogs:
            h.join(10)
        print(f"    api db-pressure p95={out['under_db_pressure']['p95_ms']}ms", flush=True)
    finally:
        api.send_signal(signal.SIGTERM)
        try:
            api.wait(15)
        except subprocess.TimeoutExpired:
            api.kill()
    return out


# ---------------------------------------------------------------------------- main --
def environment() -> dict[str, Any]:
    with session_scope() as s:
        pg = s.scalar(text("SELECT version()"))
    return {
        "host": socket.gethostname(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpus": psutil.cpu_count(),
        "cpu_model": platform.processor() or "unknown",
        "memory_gb": round(psutil.virtual_memory().total / 1e9, 1),
        "postgres": pg,
        "database_url_driver": get_settings().database_url.split("://")[0],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--services", type=int, nargs="+", default=[10, 50, 200])
    ap.add_argument("--minutes", type=int, default=5, help="minutes of synthetic telemetry per size")
    ap.add_argument("--investigations", type=int, default=24)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--port", type=int, default=8299)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "loadtest" / "results")
    args = ap.parse_args()
    if get_settings().database_url.startswith("sqlite"):
        raise SystemExit("load tests need PostgreSQL (set RCP_DATABASE_URL)")
    args.out.mkdir(parents=True, exist_ok=True)
    sampler = Sampler({"postgres": postgres_pids})

    def db_conns() -> int:
        with SessionLocal() as s:
            return int(
                s.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"))
            )

    def db_size_mb() -> float:
        with SessionLocal() as s:
            return round(s.scalar(text("SELECT pg_database_size(current_database())")) / 1e6, 1)

    sampler.extra = {"db_connections": db_conns, "db_size_mb": db_size_mb}
    sampler.start()
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "environment": environment(),
        "config": vars(args) | {"out": str(args.out)},
        "sizes": {},
    }
    for n in args.services:
        print(f"== {n} services", flush=True)
        t0 = time.time()
        seed = seed_telemetry(n, 1 if args.quick else args.minutes, seed=n)
        seed["resources"] = summarize_samples(sampler.samples, t0, time.time())
        print(
            f"    ingest {seed['spans'] + seed['logs']} rows in {seed['ingest_s']}s "
            f"({seed['ingest_rows_per_s']} rows/s)",
            flush=True,
        )
        det = run_detection()
        print(f"    detect {det['detect_s']}s, {det['incidents_opened']} incident(s)", flush=True)
        t0 = time.time()
        q = run_queue(6 if args.quick else args.investigations, args.workers, sampler, kill_one=True)
        q["resources"] = summarize_samples(sampler.samples, t0, time.time())
        print(
            f"    queue {q['completed']}/{q['investigations']} in {q['wall_s']}s "
            f"({q['throughput_per_min']}/min), kill recovery {q['worker_kill']}",
            flush=True,
        )
        with SessionLocal() as s:
            inc_id = s.scalar(select(func.min(Incident.id)))
        api = run_api(args.port, sampler, inc_id or 1, args.quick)
        report["sizes"][str(n)] = {"seed": seed, "detection": det, "queue": q, "api": api}
        (args.out / "results.json").write_text(json.dumps(report, indent=1, default=str))
    sampler.stop.set()
    (args.out / "samples.json").write_text(json.dumps(sampler.samples))
    print(f"wrote {args.out / 'results.json'}")


if __name__ == "__main__":
    main()
