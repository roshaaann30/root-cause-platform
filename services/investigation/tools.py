"""Controlled, read-only investigation tools over the evidence store and the target repo.

Isolation guarantees (covered by tests):
* tools never read ground-truth labels (``FaultInjection`` / ``Incident.injection_id``);
* source access is confined to the target repository working tree (no ``..``, no ``.git``);
* every returned artifact is registered in the EvidenceLedger so it can be cited.
"""

from __future__ import annotations

import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from rcp.models import Commit, Deployment, Incident, LocalizationResult, LogRecord, ServiceWindow, Span
from services.investigation.evidence import EvidenceLedger

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "get_incident_overview",
        "description": "Incident timing, severity, affected services and detector anomalies.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_localization",
        "description": "Fault-localization rankings (GNN fault probabilities and graph heuristics).",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_service_metrics",
        "description": "Baseline vs incident metrics (error rate, latency, traffic, CPU, memory) for one service.",
        "input_schema": {
            "type": "object",
            "properties": {"service": {"type": "string"}},
            "required": ["service"],
        },
    },
    {
        "name": "search_logs",
        "description": "Search logs in the incident window. Returns grouped error signatures with example log refs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "level": {"type": "string", "enum": ["ERROR", "WARNING", "INFO"]},
                "query": {"type": "string", "description": "case-insensitive substring"},
                "limit": {"type": "integer", "default": 10},
            },
        },
    },
    {
        "name": "get_error_traces",
        "description": "Sample traces in which the given service recorded an error during the incident.",
        "input_schema": {
            "type": "object",
            "properties": {"service": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
            "required": ["service"],
        },
    },
    {
        "name": "get_slow_traces",
        "description": "Slowest requests served by a service during the incident, vs its baseline median.",
        "input_schema": {
            "type": "object",
            "properties": {"service": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
            "required": ["service"],
        },
    },
    {
        "name": "get_trace",
        "description": "Full span tree of one trace, showing where in the call chain errors originate.",
        "input_schema": {
            "type": "object",
            "properties": {"trace_id": {"type": "string"}},
            "required": ["trace_id"],
        },
    },
    {
        "name": "list_deployments",
        "description": "Deployments (service restarts with a commit) around the incident.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_commits",
        "description": "Recent commits, optionally only those affecting a service.",
        "input_schema": {
            "type": "object",
            "properties": {"service": {"type": "string"}, "limit": {"type": "integer", "default": 10}},
        },
    },
    {
        "name": "get_commit_diff",
        "description": "Unified diff of a commit (optionally a single file).",
        "input_schema": {
            "type": "object",
            "properties": {"commit": {"type": "string"}, "path": {"type": "string"}},
            "required": ["commit"],
        },
    },
    {
        "name": "read_source",
        "description": "Read lines of a file from the deployed repository (HEAD).",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start": {"type": "integer"},
                "end": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
]

_TB_FRAME = re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>\S+)')


def traceback_frames(exc: str | None) -> list[dict[str, Any]]:
    if not exc:
        return []
    return [
        {"file": m["file"], "line": int(m["line"]), "function": m["func"]} for m in _TB_FRAME.finditer(exc)
    ]


def _short_exc(exc: str | None, lines: int = 8) -> str | None:
    if not exc:
        return None
    return "\n".join(exc.strip().splitlines()[-lines:])


class InvestigationTools:
    def __init__(self, session: Session, incident_id: int, repo: Path, ledger: EvidenceLedger) -> None:
        self.s = session
        self.repo = repo.resolve()
        self.ledger = ledger
        inc = session.get(Incident, incident_id)
        if inc is None:
            raise ValueError(f"incident {incident_id} not found")
        self.incident = inc
        end = inc.summary.get("window_range", [None, None])[1]
        self.t0 = inc.started_at - timedelta(seconds=15)
        last_window = datetime.fromisoformat(end) if end else inc.started_at
        self.t1 = last_window + timedelta(seconds=30)

    # ------------------------------------------------------------------------------------
    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self, name, None)
        if fn is None or name.startswith("_") or name == "call":
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**(args or {}))
        except TypeError as exc:
            return {"error": f"bad arguments for {name}: {exc}"}
        except (ValueError, FileNotFoundError, PermissionError) as exc:
            return {"error": str(exc)}

    def get_incident_overview(self) -> dict[str, Any]:
        inc = self.incident
        anomalies = sorted(inc.anomalies, key=lambda a: -a.score)[:25]
        by_service: dict[str, list[dict]] = defaultdict(list)
        for a in anomalies:
            ref = self.ledger.add(f"anomaly:{a.id}", f"{a.detector} on {a.service}")
            by_service[a.service].append(
                {
                    "ref": ref,
                    "detector": a.detector,
                    "metric": a.metric,
                    "window": a.window_start.isoformat(),
                    "score": round(a.score, 2),
                    "observed": a.observed,
                    "baseline": a.baseline,
                }
            )
        return {
            "incident_id": inc.id,
            "title": inc.title,
            "severity": inc.severity,
            "started_at": inc.started_at.isoformat(),
            "affected_services": inc.affected_services,
            "detectors": inc.summary.get("detectors"),
            "anomalies_by_service": dict(by_service),
        }

    def get_localization(self) -> dict[str, Any]:
        rows = self.s.scalars(
            select(LocalizationResult).where(LocalizationResult.incident_id == self.incident.id)
        )
        out = {}
        for r in rows:
            self.ledger.add(f"localization:{r.method}", f"ranking by {r.method}")
            out[r.method] = [{"service": x["service"], "score": round(x["score"], 4)} for x in r.ranking[:5]]
        return {
            "ref_prefix": "localization:",
            "rankings": out,
            "note": "mlp/graphsage/gat scores are fault probabilities; heuristic scores are unnormalized",
        }

    def get_service_metrics(self, service: str) -> dict[str, Any]:
        rows = self.s.scalars(
            select(ServiceWindow).where(ServiceWindow.service == service).order_by(ServiceWindow.window_start)
        ).all()
        if not rows:
            raise ValueError(f"no metrics for service {service!r}")
        base = [r for r in rows if r.window_start < self.incident.started_at]
        cur = [r for r in rows if self.incident.started_at <= r.window_start <= self.t1]

        def agg(rs: list[ServiceWindow]) -> dict[str, Any]:
            if not rs:
                return {}
            req = sum(r.request_count for r in rs)
            cpu = [r.cpu_percent for r in rs if r.cpu_percent is not None]
            mem = [r.memory_mb for r in rs if r.memory_mb is not None]
            return {
                "windows": len(rs),
                "requests_per_window": round(req / len(rs), 1),
                "error_rate": round(sum(r.error_count for r in rs) / max(1, req), 4),
                "p50_ms": round(float(np.median([r.latency_p50_ms for r in rs])), 1),
                "p95_ms": round(float(np.median([r.latency_p95_ms for r in rs])), 1),
                "p99_ms": round(float(np.max([r.latency_p99_ms for r in rs])), 1),
                "cpu_percent": round(float(np.mean(cpu)), 1) if cpu else None,
                "memory_mb": round(float(np.max(mem)), 1) if mem else None,
                "deploy_events": sum(r.deploy_event for r in rs),
            }

        ref = self.ledger.add(f"metrics:{service}", f"baseline vs incident metrics for {service}")
        return {"ref": ref, "service": service, "baseline": agg(base), "incident": agg(cur)}

    def search_logs(
        self, service: str | None = None, level: str | None = None, query: str | None = None, limit: int = 10
    ) -> dict[str, Any]:
        q = select(LogRecord).where(and_(LogRecord.ts >= self.t0, LogRecord.ts <= self.t1))
        if service:
            q = q.where(LogRecord.service == service)
        if level:
            q = q.where(LogRecord.level == level.upper())
        if query:
            q = q.where(LogRecord.message.ilike(f"%{query}%") | LogRecord.exception.ilike(f"%{query}%"))
        rows = self.s.scalars(q.order_by(LogRecord.ts).limit(5000)).all()
        groups: dict[tuple, list[LogRecord]] = defaultdict(list)
        for r in rows:
            last = (r.exception or "").strip().splitlines()[-1:] or [""]
            groups[
                (r.service, r.level, re.sub(r"\b[0-9a-f]{8,}\b|\d+", "<n>", r.message)[:120], last[0][:160])
            ].append(r)
        out = []
        for (svc, lvl, _msg, _exc), recs in sorted(groups.items(), key=lambda kv: -len(kv[1]))[
            : max(1, limit)
        ]:
            ex = recs[0]
            ref = self.ledger.add(f"log:{ex.id}", f"{svc} {lvl}: {ex.message[:80]}")
            if ex.trace_id:
                self.ledger.add(f"trace:{ex.trace_id}", f"trace of {ref}")
            out.append(
                {
                    "service": svc,
                    "level": lvl,
                    "count": len(recs),
                    "message": ex.message,
                    "exception_tail": _short_exc(ex.exception),
                    "first_seen": recs[0].ts.isoformat(),
                    "last_seen": recs[-1].ts.isoformat(),
                    "example_ref": ref,
                    "example_trace_id": ex.trace_id,
                    "frames": traceback_frames(ex.exception)[-3:],
                    "more_refs": [f"log:{r.id}" for r in recs[1:4]],
                }
            )
            for r in recs[1:4]:
                self.ledger.add(f"log:{r.id}", f"{svc} {lvl}: {r.message[:80]}")
        return {"total_matching": len(rows), "groups": out}

    def get_error_traces(self, service: str, limit: int = 5) -> dict[str, Any]:
        q = (
            select(Span.trace_id)
            .where(
                Span.service == service,
                Span.kind == "SERVER",
                Span.status_code == "ERROR",
                Span.start_time >= self.t0,
                Span.start_time <= self.t1,
            )
            .group_by(Span.trace_id)
            .limit(limit)
        )
        ids = list(self.s.scalars(q))
        total = (
            self.s.query(Span)
            .filter(
                Span.service == service,
                Span.kind == "SERVER",
                Span.status_code == "ERROR",
                Span.start_time >= self.t0,
                Span.start_time <= self.t1,
            )
            .count()
        )
        for t in ids:
            self.ledger.add(f"trace:{t}", f"error trace through {service}")
        return {
            "service": service,
            "error_spans_in_window": total,
            "trace_ids": ids,
            "refs": [f"trace:{t}" for t in ids],
        }

    def get_slow_traces(self, service: str, limit: int = 5) -> dict[str, Any]:
        base = self.s.scalars(
            select(Span.duration_ms)
            .where(
                Span.service == service,
                Span.kind == "SERVER",
                Span.start_time < self.incident.started_at,
                Span.start_time >= self.incident.started_at - timedelta(minutes=5),
            )
            .limit(5000)
        ).all()
        rows = self.s.execute(
            select(Span.trace_id, Span.duration_ms)
            .where(
                Span.service == service,
                Span.kind == "SERVER",
                Span.start_time >= self.incident.started_at,
                Span.start_time <= self.t1,
            )
            .order_by(Span.duration_ms.desc())
            .limit(limit)
        ).all()
        for t, _ in rows:
            self.ledger.add(f"trace:{t}", f"slow request through {service}")
        return {
            "service": service,
            "baseline_median_ms": round(float(np.median(base)), 1) if base else None,
            "slowest": [{"trace_id": t, "ref": f"trace:{t}", "duration_ms": round(d, 1)} for t, d in rows],
        }

    def get_trace(self, trace_id: str) -> dict[str, Any]:
        spans = self.s.scalars(select(Span).where(Span.trace_id == trace_id).order_by(Span.start_time)).all()
        if not spans:
            raise ValueError(f"trace {trace_id} not found")
        children = defaultdict(list)
        ids = {sp.span_id for sp in spans}
        for sp in spans:
            children[sp.parent_span_id if sp.parent_span_id in ids else None].append(sp)

        def node(sp: Span, depth: int) -> list[dict]:
            row = {
                "depth": depth,
                "span_ref": f"span:{sp.span_id}",
                "service": sp.service,
                "name": sp.name,
                "kind": sp.kind,
                "duration_ms": round(sp.duration_ms, 1),
                "status": sp.status_code,
                "http_status": sp.http_status,
                "peer": sp.peer_service,
                "exception": sp.attributes.get("exception.type"),
            }
            self.ledger.add(f"span:{sp.span_id}", f"{sp.service} {sp.name}")
            out = [row]
            for c in children[sp.span_id]:
                out += node(c, depth + 1)
            return out

        tree = [r for root in children[None] for r in node(root, 0)]
        errs = [r for r in tree if r["status"] == "ERROR"]
        origin = max(errs, key=lambda r: r["depth"]) if errs else None
        # self time = span duration minus time spent in its direct children
        by_id = {sp.span_id: sp for sp in spans}
        child_ms: dict[str, float] = defaultdict(float)
        for sp in spans:
            if sp.parent_span_id in by_id:
                child_ms[sp.parent_span_id] += sp.duration_ms
        selfs = [(max(0.0, sp.duration_ms - child_ms[sp.span_id]), sp) for sp in spans]
        st, slow = max(selfs, key=lambda x: x[0])
        slowest_self = {
            "service": slow.peer_service if slow.kind == "CLIENT" and slow.peer_service else slow.service,
            "span": slow.name,
            "kind": slow.kind,
            "self_ms": round(st, 1),
        }
        self.ledger.add(f"trace:{trace_id}", "trace inspected")
        return {
            "trace_id": trace_id,
            "ref": f"trace:{trace_id}",
            "spans": tree,
            "deepest_error": origin,
            "slowest_self_time": slowest_self,
            "total_ms": round(max(s.duration_ms for s in spans), 1),
        }

    def list_deployments(self) -> dict[str, Any]:
        rows = self.s.scalars(select(Deployment).order_by(Deployment.deployed_at)).all()
        last_commit: dict[str, str] = {}
        out = []
        for d in rows:
            changed = last_commit.get(d.service) not in (None, d.commit_hash)
            last_commit[d.service] = d.commit_hash
            near = self.t0 - timedelta(minutes=30) <= d.deployed_at <= self.t1
            if changed and near:
                ref = self.ledger.add(f"deploy:{d.id}", f"{d.service} deployed {d.commit_hash[:8]}")
                self.ledger.add(f"commit:{d.commit_hash}", "deployed commit")
                c = self.s.get(Commit, d.commit_hash)
                out.append(
                    {
                        "ref": ref,
                        "service": d.service,
                        "commit": d.commit_hash,
                        "deployed_at": d.deployed_at.isoformat(),
                        "seconds_before_incident": round(
                            (self.incident.started_at - d.deployed_at).total_seconds()
                        ),
                        "message": c.message if c else None,
                        "author": c.author if c else None,
                    }
                )
        return {"deployments": out, "note": "only deployments that changed a service's running commit"}

    def list_commits(self, service: str | None = None, limit: int = 10) -> dict[str, Any]:
        rows = self.s.scalars(select(Commit).order_by(Commit.committed_at.desc()).limit(200)).all()
        out = []
        for c in rows:
            if service and service not in c.services:
                continue
            self.ledger.add(f"commit:{c.hash}", c.message[:80])
            out.append(
                {
                    "ref": f"commit:{c.hash}",
                    "hash": c.hash,
                    "author": c.author,
                    "committed_at": c.committed_at.isoformat(),
                    "message": c.message.splitlines()[0],
                    "files": c.files,
                    "services": c.services,
                }
            )
            if len(out) >= limit:
                break
        return {"commits": out}

    def get_commit_diff(self, commit: str, path: str | None = None) -> dict[str, Any]:
        c = (
            self.s.get(Commit, commit)
            or self.s.scalars(select(Commit).where(Commit.hash.like(f"{commit}%"))).first()
        )
        if c is None:
            raise ValueError(f"commit {commit} not found")
        diff = c.diff
        if path:
            parts = re.split(r"(?=^diff --git )", diff, flags=re.M)
            diff = "".join(p for p in parts if p.startswith(f"diff --git a/{path} "))
        self.ledger.add(f"commit:{c.hash}", c.message[:80])
        return {
            "ref": f"commit:{c.hash}",
            "hash": c.hash,
            "message": c.message,
            "files": c.files,
            "diff": diff[:12000],
            "truncated": len(diff) > 12000,
        }

    def read_source(self, path: str, start: int = 1, end: int | None = None) -> dict[str, Any]:
        rel = Path(path)
        if rel.is_absolute() or ".." in rel.parts or (rel.parts and rel.parts[0] == ".git"):
            raise PermissionError("path must be relative to the repository root, without '..' or .git")
        full = (self.repo / rel).resolve()
        if not full.is_relative_to(self.repo) or not full.is_file():
            raise FileNotFoundError(f"{path} not found in repository")
        lines = full.read_text().splitlines()
        start = max(1, start)
        end = min(len(lines), end or start + 60, start + 200)
        ref = self.ledger.add(f"file:{rel.as_posix()}#L{start}-L{end}", f"source {rel}")
        head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        return {
            "ref": ref,
            "path": rel.as_posix(),
            "commit": head,
            "start": start,
            "end": end,
            "content": "\n".join(f"{i:4d}  {lines[i - 1]}" for i in range(start, end + 1)),
        }
