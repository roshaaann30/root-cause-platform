"""Incidents, their evidence (logs, traces) and the service graph."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from rcp.config import get_settings
from rcp.models import (
    Dependency,
    Deployment,
    FaultInjection,
    Incident,
    Investigation,
    LocalizationResult,
    LogRecord,
    Service,
    ServiceWindow,
    Span,
)
from services.api import serializers as ser
from services.api.auth import current_user
from services.api.deps import get_db
from services.api.pagination import PageParams, page_params, paginate

router = APIRouter(dependencies=[Depends(current_user)])


# ------------------------------------------------------------------------ incidents --
@router.get("/api/incidents")
def list_incidents(
    response: Response,
    page: PageParams = Depends(page_params),
    status: str | None = None,
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    q = select(Incident)
    if status:
        q = q.where(Incident.status == status)
    rows = paginate(
        q,
        [(Incident.started_at, True), (Incident.id, True)],
        page,
        lambda st: db.scalars(st).all(),
        lambda i: [i.started_at, i.id],
        response,
    )
    return [ser.incident_brief(i) for i in rows]


SERIES_MAX_SERVICES = 12
SERIES_TOP_RANKED = 5


DEPLOY_LOOKBACK = timedelta(minutes=30)


def _changing_deployments(db: Session, since: datetime, until: datetime) -> list[Deployment]:
    """Deployments in [since, until] that changed what a service runs.

    Reads only the deployments inside the window plus, per service deployed in it, the single latest
    deployment before ``since`` (to know what it ran before). The old version scanned every deployment
    in history up to ``until``."""
    recent = db.scalars(
        select(Deployment)
        .where(Deployment.deployed_at.between(since, until))
        .order_by(Deployment.deployed_at, Deployment.id)
    ).all()
    services = {d.service for d in recent}
    last_commit: dict[str, str] = {}
    if services:
        latest = (
            select(Deployment.service, func.max(Deployment.deployed_at).label("at"))
            .where(Deployment.deployed_at < since, Deployment.service.in_(services))
            .group_by(Deployment.service)
            .subquery()
        )
        for svc, commit in db.execute(
            select(Deployment.service, Deployment.commit_hash).join(
                latest, (Deployment.service == latest.c.service) & (Deployment.deployed_at == latest.c.at)
            )
        ):
            last_commit[svc] = commit
    out = []
    for d in recent:
        if last_commit.get(d.service) not in (None, d.commit_hash):
            out.append(d)
        last_commit[d.service] = d.commit_hash
    return out


@router.get("/api/incidents/{incident_id}")
def get_incident(incident_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    inc = db.get(Incident, incident_id)
    if inc is None:
        raise HTTPException(404, "incident not found")
    loc = {
        r.method: r.ranking
        for r in db.scalars(select(LocalizationResult).where(LocalizationResult.incident_id == incident_id))
    }
    lo = inc.started_at - timedelta(minutes=2)
    hi = inc.started_at + timedelta(minutes=3)
    # Only the services worth charting: affected, anomalous, and the top of the primary ranking. Returning
    # every service made this endpoint O(services x windows) and saturated the API at 200 services
    # (docs/LOAD_TESTING.md); a chart with more than a dozen lines is unreadable anyway.
    primary = loc.get(get_settings().localization_model) or next(iter(loc.values()), [])
    wanted = list(
        dict.fromkeys(
            [
                *(inc.affected_services or []),
                *(a.service for a in inc.anomalies),
                *(r["service"] for r in primary[:SERIES_TOP_RANKED]),
            ]
        )
    )[:SERIES_MAX_SERVICES]
    series: dict[str, list[dict]] = defaultdict(list)
    for row in db.execute(
        select(
            ServiceWindow.service,
            ServiceWindow.window_start,
            ServiceWindow.error_count,
            ServiceWindow.request_count,
            ServiceWindow.latency_p95_ms,
            ServiceWindow.cpu_percent,
            ServiceWindow.memory_mb,
            ServiceWindow.deploy_event,
        )
        .where(ServiceWindow.window_start.between(lo, hi), ServiceWindow.service.in_(wanted))
        .order_by(ServiceWindow.window_start)
    ):
        series[row.service].append(
            {
                "t": row.window_start,
                "error_rate": row.error_count / max(1, row.request_count),
                "p95_ms": row.latency_p95_ms,
                "requests": row.request_count,
                "cpu": row.cpu_percent,
                "memory_mb": row.memory_mb,
                "deploy": row.deploy_event,
            }
        )
    deploys = _changing_deployments(db, lo - DEPLOY_LOOKBACK, hi)
    invs = db.scalars(
        select(Investigation)
        .where(Investigation.incident_id == incident_id)
        .order_by(Investigation.id.desc())
    ).all()
    label = db.get(FaultInjection, inc.injection_id) if inc.injection_id else None
    return {
        **ser.incident_brief(inc),
        "summary": inc.summary,
        "anomalies": [ser.anomaly(a) for a in sorted(inc.anomalies, key=lambda a: a.window_start)],
        "localization": loc,
        "primary_localization_method": get_settings().localization_model,
        "series": series,
        "deployments": [
            {"service": d.service, "commit": d.commit_hash, "deployed_at": d.deployed_at} for d in deploys
        ],
        "investigations": [ser.investigation(i, with_steps=False) for i in invs],
        "evaluation_label": {
            "scenario": label.scenario,
            "fault_type": label.fault_type,
            "root_cause": label.target_service,
            "started_at": label.started_at,
        }
        if label
        else None,
    }


@router.get("/api/incidents/{incident_id}/logs")
def incident_logs(
    incident_id: int,
    service: str | None = None,
    level: str | None = None,
    q: str | None = None,
    limit: int = Query(100, le=500),
    db: Session = Depends(get_db),
):
    inc = db.get(Incident, incident_id)
    if inc is None:
        raise HTTPException(404, "incident not found")
    stmt = select(LogRecord).where(
        LogRecord.ts.between(inc.started_at - timedelta(seconds=30), inc.started_at + timedelta(minutes=3))
    )
    if service:
        stmt = stmt.where(LogRecord.service == service)
    if level:
        stmt = stmt.where(LogRecord.level == level.upper())
    if q:
        stmt = stmt.where(LogRecord.message.ilike(f"%{q}%"))
    rows = db.scalars(stmt.order_by(LogRecord.ts.desc()).limit(limit)).all()
    return [
        {
            "id": r.id,
            "ref": f"log:{r.id}",
            "ts": r.ts,
            "service": r.service,
            "level": r.level,
            "message": r.message,
            "trace_id": r.trace_id,
            "exception": r.exception,
        }
        for r in rows
    ]


@router.get("/api/logs/{log_id}")
def get_log(log_id: int, db: Session = Depends(get_db)):
    r = db.get(LogRecord, log_id)
    if r is None:
        raise HTTPException(404, "log not found")
    return {
        "id": r.id,
        "ts": r.ts,
        "service": r.service,
        "level": r.level,
        "message": r.message,
        "trace_id": r.trace_id,
        "span_id": r.span_id,
        "exception": r.exception,
        "attributes": r.attributes,
    }


@router.get("/api/traces/{trace_id}")
def get_trace(trace_id: str, db: Session = Depends(get_db)):
    spans = db.scalars(select(Span).where(Span.trace_id == trace_id).order_by(Span.start_time)).all()
    if not spans:
        raise HTTPException(404, "trace not found")
    t0 = spans[0].start_time
    return {
        "trace_id": trace_id,
        "spans": [
            {
                "span_id": s.span_id,
                "parent_span_id": s.parent_span_id,
                "service": s.service,
                "name": s.name,
                "kind": s.kind,
                "offset_ms": (s.start_time - t0).total_seconds() * 1000,
                "duration_ms": s.duration_ms,
                "status": s.status_code,
                "http_status": s.http_status,
                "peer": s.peer_service,
                "exception": s.attributes.get("exception.type"),
                "exception_message": s.attributes.get("exception.message"),
            }
            for s in spans
        ],
    }


# ---------------------------------------------------------------------------- graph --
@router.get("/api/graph")
def service_graph(incident_id: int | None = None, db: Session = Depends(get_db)) -> dict[str, Any]:
    services = db.scalars(select(Service)).all()
    deps = db.scalars(select(Dependency)).all()
    inc = (
        db.get(Incident, incident_id)
        if incident_id
        else db.scalars(select(Incident).order_by(Incident.started_at.desc())).first()
    )
    probs: dict[str, float] = {}
    if inc:
        r = db.scalars(
            select(LocalizationResult).where(
                LocalizationResult.incident_id == inc.id,
                LocalizationResult.method == get_settings().localization_model,
            )
        ).first()
        if r:
            probs = {x["service"]: x["score"] for x in r.ranking}
    health: dict[str, dict] = {}
    edge_err: dict[tuple[str, str], dict] = {}
    if inc:
        lo, hi = inc.started_at, inc.started_at + timedelta(minutes=2)
        for row in db.execute(
            select(
                ServiceWindow.service,
                func.sum(ServiceWindow.request_count),
                func.sum(ServiceWindow.error_count),
                func.avg(ServiceWindow.latency_p95_ms),
            )
            .where(ServiceWindow.window_start.between(lo, hi))
            .group_by(ServiceWindow.service)
        ):
            svc, req, err, p95 = str(row[0]), int(row[1] or 0), int(row[2] or 0), float(row[3] or 0)
            health[svc] = {"error_rate": err / max(1, req), "p95_ms": p95, "requests": req}
        for row in db.execute(
            select(
                Span.service,
                Span.peer_service,
                func.count(),
                func.sum(case((Span.status_code == "ERROR", 1), else_=0)),
            )
            .where(Span.kind == "CLIENT", Span.start_time.between(lo, hi))
            .group_by(Span.service, Span.peer_service)
        ):
            edge_err[(str(row[0]), str(row[1]))] = {"calls": int(row[2]), "errors": int(row[3] or 0)}
    return {
        "incident_id": inc.id if inc else None,
        "nodes": [
            {
                "id": s.name,
                "kind": s.kind,
                "fault_probability": probs.get(s.name),
                "health": health.get(s.name),
            }
            for s in services
        ],
        "edges": [
            {
                "source": d.source,
                "target": d.target,
                "call_count": d.call_count,
                **edge_err.get((d.source, d.target), {"calls": 0, "errors": 0}),
            }
            for d in deps
        ],
    }
