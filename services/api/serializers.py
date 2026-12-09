"""ORM -> JSON helpers for the API."""

from __future__ import annotations

from typing import Any

from rcp.models import Anomaly, Incident, Investigation, InvestigationStep, Patch, VerificationRun


def incident_brief(i: Incident) -> dict[str, Any]:
    return {"id": i.id, "title": i.title, "status": i.status, "severity": i.severity,
            "started_at": i.started_at, "detected_at": i.detected_at, "resolved_at": i.resolved_at,
            "affected_services": i.affected_services, "anomaly_count": len(i.anomalies),
            "detectors": i.summary.get("detectors", [])}


def anomaly(a: Anomaly) -> dict[str, Any]:
    return {"id": a.id, "service": a.service, "window_start": a.window_start, "detector": a.detector,
            "metric": a.metric, "score": a.score, "observed": a.observed, "baseline": a.baseline}


def step(s: InvestigationStep) -> dict[str, Any]:
    return {"seq": s.seq, "kind": s.kind, "title": s.title, "detail": s.detail, "created_at": s.created_at}


def verification(v: VerificationRun) -> dict[str, Any]:
    return {"id": v.id, "status": v.status, "sandbox": v.sandbox, "baseline": v.baseline, "patched": v.patched,
            "verdict_reason": v.verdict_reason, "log": v.log, "duration_s": v.duration_s, "created_at": v.created_at}


def patch(p: Patch, with_log: bool = False) -> dict[str, Any]:
    runs = [verification(v) for v in p.verifications]
    if not with_log:
        for r in runs:
            r["log"] = r["log"][-2000:]
    return {"id": p.id, "investigation_id": p.investigation_id, "incident_id": p.incident_id,
            "iteration": p.iteration, "files": p.files, "diff": p.diff, "rationale": p.rationale,
            "evidence": p.evidence, "base_commit": p.base_commit, "status": p.status, "created_at": p.created_at,
            "staging_branch": p.staging_branch, "verifications": runs}


def investigation(inv: Investigation, with_steps: bool = True) -> dict[str, Any]:
    out = {"id": inv.id, "incident_id": inv.incident_id, "status": inv.status, "provider": inv.provider,
           "started_at": inv.started_at, "finished_at": inv.finished_at, "report": inv.report, "error": inv.error,
           "tool_calls": inv.tool_calls}
    if with_steps:
        out["steps"] = [step(s) for s in inv.steps]
    return out
