"""Dashboard overview: aggregate figures, bounded in cost."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from rcp.config import get_settings
from rcp.models import (
    Anomaly,
    Approval,
    Incident,
    Investigation,
    LogRecord,
    Patch,
    Service,
    ServiceWindow,
    Span,
)
from services.api import serializers as ser
from services.api.auth import current_user
from services.api.deps import get_db

router = APIRouter(dependencies=[Depends(current_user)])


# ------------------------------------------------------------------------- overview --
def load_results() -> dict[str, Any]:
    out: dict[str, Any] = {}
    rd = get_settings().results_dir
    for name in ("summary.json", "summary_quick.json"):
        if (rd / name).exists():
            out["offline"] = json.loads((rd / name).read_text())
            break
    if (rd / "live_benchmark.json").exists():
        out["live"] = json.loads((rd / "live_benchmark.json").read_text())
    return out


OVERVIEW_TRAFFIC_WINDOW = timedelta(hours=1)
OVERVIEW_INVESTIGATION_SAMPLE = 500


def _avg_seconds(db: Session, end: Any, start: Any) -> Any:
    """SQL expression: mean of (end - start) in seconds, for the database in use."""
    if db.get_bind().dialect.name == "postgresql":
        return func.avg(func.extract("epoch", end - start))
    return func.avg((func.julianday(end) - func.julianday(start)) * 86400.0)


@router.get("/api/overview")
def overview(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Dashboard summary. Every figure is an aggregate computed in SQL or a bounded slice: the cost of
    this request does not grow with the number of incidents, investigations or approvals ever stored.
    The traffic chart covers the last hour of windows; the mean investigation duration is taken over
    the most recent 500 investigations."""
    n_incidents = db.scalar(select(func.count()).select_from(Incident)) or 0
    open_incidents = db.scalar(
        select(func.count()).select_from(Incident).where(Incident.status != "resolved")
    )
    active = db.scalar(
        select(func.count())
        .select_from(Investigation)
        .where(Investigation.status.in_(["queued", "running", "retrying"]))
    )
    mttr = db.scalar(
        select(_avg_seconds(db, Incident.resolved_at, Incident.started_at)).where(
            Incident.resolved_at.is_not(None)
        )
    )
    diag = db.scalar(
        select(_avg_seconds(db, Investigation.finished_at, Incident.started_at))
        .join(Incident, Incident.id == Investigation.incident_id)
        .where(Investigation.status == "completed", Investigation.finished_at.is_not(None))
    )
    reports: Sequence[Any] = db.scalars(
        select(Investigation.report)
        .where(Investigation.report.is_not(None))
        .order_by(Investigation.id.desc())
        .limit(OVERVIEW_INVESTIGATION_SAMPLE)
    ).all()
    inv_secs = [
        float(r["investigation_seconds"])
        for r in reports
        if isinstance(r, dict) and r.get("investigation_seconds") is not None
    ]
    decided = db.execute(
        select(func.count(), func.sum(case((Approval.decision == "approved", 1), else_=0)))
    ).one()
    n_decisions, n_approved = int(decided[0] or 0), int(decided[1] or 0)
    results = load_results()
    model = {}
    if "offline" in results:
        r = results["offline"]
        det = r["detection"][r["best_detector"]]["test"]["event"]
        loc = r["localization"]["methods"]
        model = {
            "best_detector": r["best_detector"],
            "detection_precision": det["precision"],
            "detection_recall": det["recall"],
            "primary_model": get_settings().localization_model,
            "primary_top1": loc[get_settings().localization_model]["test"]["top1"]["mean"],
            "primary_top3": loc[get_settings().localization_model]["test"]["top3"]["mean"],
            "graphsage_top1": loc["graphsage"]["test"]["top1"]["mean"],
            "graphsage_top3": loc["graphsage"]["test"]["top3"]["mean"],
            "best_heuristic_top1": max(v["test"]["top1"] for k, v in loc.items() if v["kind"] == "baseline"),
        }
    sev = dict(db.execute(select(Incident.severity, func.count()).group_by(Incident.severity)).all())
    recent = db.scalars(
        select(Incident).order_by(Incident.started_at.desc(), Incident.id.desc()).limit(8)
    ).all()
    newest = db.scalar(select(func.max(ServiceWindow.window_start)))
    windows: list[Any] = []
    an_map: dict[Any, int] = {}
    if newest is not None:
        since = newest - OVERVIEW_TRAFFIC_WINDOW
        windows = list(
            db.execute(
                select(
                    ServiceWindow.window_start,
                    func.sum(ServiceWindow.request_count),
                    func.sum(ServiceWindow.error_count),
                )
                .where(ServiceWindow.window_start >= since)
                .group_by(ServiceWindow.window_start)
                .order_by(ServiceWindow.window_start)
            ).all()
        )
        an_map = dict(
            db.execute(
                select(Anomaly.window_start, func.count())
                .where(Anomaly.window_start >= since)
                .group_by(Anomaly.window_start)
            ).all()
        )
    return {
        "totals": {
            "incidents": n_incidents,
            "open_incidents": open_incidents,
            "active_investigations": active,
            "anomalies": db.scalar(select(func.count()).select_from(Anomaly)),
            "services": db.scalar(select(func.count()).select_from(Service)),
            "verified_patches": db.scalar(
                select(func.count()).select_from(Patch).where(Patch.status.in_(["verified", "approved"]))
            ),
            "spans": _estimated_rows(db, Span),
            "logs": _estimated_rows(db, LogRecord),
        },
        "mttr_seconds": float(mttr) if mttr is not None else None,
        "mean_time_to_diagnosis_seconds": float(diag) if diag is not None else None,
        "mean_investigation_seconds": float(np.mean(inv_secs)) if inv_secs else None,
        "fix_acceptance_rate": (n_approved / n_decisions) if n_decisions else None,
        "human_decisions": n_decisions,
        "severity": sev,
        "model": model,
        "recent_incidents": [ser.incident_brief(i) for i in recent],
        "traffic": [
            {"t": w, "requests": int(r or 0), "errors": int(e or 0), "anomalies": an_map.get(w, 0)}
            for w, r, e in windows
        ],
    }


def _estimated_rows(db: Session, model: Any) -> int:
    """Row count of a (partitioned, potentially huge) telemetry table. On PostgreSQL this reads the
    planner's estimate instead of COUNT(*), which scans every partition; elsewhere it counts."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text

        est = db.scalar(
            text(
                "SELECT COALESCE(SUM(GREATEST(c.reltuples, 0)), 0)::bigint FROM pg_inherits i "
                "JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = CAST(:t AS regclass)"
            ),
            {"t": model.__tablename__},
        )
        if est:  # 0 means "never analysed" as often as "empty": count those exactly
            return int(str(est))
    return int(db.scalar(select(func.count()).select_from(model)) or 0)
