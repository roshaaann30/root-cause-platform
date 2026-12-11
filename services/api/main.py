"""Platform REST API (FastAPI)."""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse

from rcp import jobs, throttle
from rcp.config import REPO_ROOT, get_settings
from rcp.db import SessionLocal
from rcp.logging import configure_logging, get_logger
from rcp.models import (
    Anomaly,
    Approval,
    AuditEvent,
    Dependency,
    Deployment,
    FaultInjection,
    Incident,
    Investigation,
    InvestigationStep,
    Job,
    LocalizationResult,
    LogRecord,
    Patch,
    Service,
    ServiceWindow,
    Span,
    User,
)
from rcp.partitions import stats as partition_stats
from rcp.security import (
    AuthError,
    audit,
    authenticate,
    create_user,
    issue_token,
    revoke_token,
    revoke_user_tokens,
    verify_audit_chain,
)
from services.api import serializers as ser
from services.api.auth import Principal, current_principal, current_user, require_role
from services.api.deps import get_db
from services.api.pagination import PageParams, page_params, paginate
from services.investigation.agent import start_investigation
from services.verification.approval import ApprovalError, ApprovalForbidden, decide
from services.verification.sandbox import SandboxEnvironmentError, SandboxUnavailable, select_backend

configure_logging(get_settings().log_level)
log = get_logger("rcp.api")
app = FastAPI(title="Software Failure Intelligence API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().api_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Authorization", "Content-Type", "X-RCP-CSRF"],
    expose_headers=["X-Next-Cursor"],
)
# every /api route except /api/health and /api/auth/login requires an authenticated user
api = APIRouter(dependencies=[Depends(current_user)])

HTTP_REQUESTS = Counter("rcp_api_requests_total", "API requests", ["route", "status"])
HTTP_LATENCY = Histogram("rcp_api_request_seconds", "API latency", ["route"])
INVESTIGATIONS = Counter("rcp_investigations_total", "Investigations requested", ["status"])
JOBS = Gauge("rcp_jobs", "Jobs in the durable queue by status", ["status"])
PARTITION_BYTES = Gauge("rcp_partition_bytes", "Size of each telemetry partition", ["table", "partition"])
PARTITION_ROWS = Gauge(
    "rcp_partition_rows_estimate", "Estimated rows per telemetry partition", ["table", "partition"]
)

if get_settings().embedded_worker:  # development convenience only; production runs `rcp worker`
    from services.worker import start_embedded

    start_embedded()


@app.middleware("http")
async def metrics_mw(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    path = getattr(route, "path", "unmatched")
    HTTP_REQUESTS.labels(path, str(response.status_code)).inc()
    HTTP_LATENCY.labels(path).observe(time.perf_counter() - started)
    return response


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    try:
        with SessionLocal() as s:
            depth = jobs.queue_depth(s)
        for st in ("queued", "running", "retrying", "completed", "failed", "cancelled"):
            JOBS.labels(st).set(depth.get(st, 0))
        with SessionLocal() as s:
            for ps in partition_stats(s):
                PARTITION_BYTES.labels(ps.table, ps.partition).set(ps.bytes)
                PARTITION_ROWS.labels(ps.table, ps.partition).set(ps.rows_estimate)
    except Exception:  # noqa: BLE001 - metrics must not fail because the database is down
        log.warning("could not read queue depth for /metrics")
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


_SANDBOX_STATUS: dict[str, Any] = {"at": 0.0, "value": None}


def _sandbox_status() -> str:
    """Probe the sandbox at most every 5 minutes (it spawns processes); the result is informational:
    patch verification runs in the workers, which validate their own sandbox before every run."""
    if time.monotonic() - _SANDBOX_STATUS["at"] > 300 or _SANDBOX_STATUS["value"] is None:
        try:
            value = select_backend(get_settings()).name
        except (SandboxUnavailable, SandboxEnvironmentError):
            value = "unavailable"
        _SANDBOX_STATUS.update(at=time.monotonic(), value=value)
    return str(_SANDBOX_STATUS["value"])


@app.get("/api/health")
def health(db: Session = Depends(get_db)) -> dict[str, Any]:
    db.execute(select(1))
    return {
        "status": "ok",
        "llm_provider": get_settings().llm_provider,
        "sandbox": _sandbox_status(),
        "queue": jobs.queue_depth(db),
    }


# ----------------------------------------------------------------------------- auth --
class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    mode: str = Field("cookie", pattern="^(cookie|token)$")


def _user_out(u: User) -> dict[str, Any]:
    return {
        "id": u.id,
        "username": u.username,
        "role": u.role,
        "is_active": u.is_active,
        "created_at": u.created_at,
        "last_login_at": u.last_login_at,
    }


@app.post("/api/auth/login")
def login(
    body: LoginBody, request: Request, response: Response, db: Session = Depends(get_db)
) -> dict[str, Any]:
    s = get_settings()
    ip = request.client.host if request.client else "unknown"
    try:
        throttle.check(db, ip, body.username)  # before hashing: a throttled attempt costs one SELECT
    except throttle.Throttled as exc:
        raise HTTPException(
            429, "too many failed login attempts", headers={"Retry-After": str(exc.retry_after_s)}
        ) from None
    try:
        user = authenticate(db, body.username, body.password)
    except AuthError:
        throttle.record_failure(db, ip, body.username)
        db.commit()  # persist the throttle counters (and, for real accounts, the audit event)
        raise HTTPException(401, "invalid credentials") from None
    throttle.record_success(db, body.username)
    ttl = timedelta(minutes=s.auth_token_ttl_minutes)
    token, row = issue_token(db, user, ttl, label=body.mode)
    audit(db, user, "auth.login", "user", user.id, {"mode": body.mode, "token_id": row.id})
    db.commit()
    out: dict[str, Any] = {"user": _user_out(user), "expires_at": row.expires_at}
    if body.mode == "cookie":
        response.set_cookie(
            s.auth_cookie_name,
            token,
            max_age=int(ttl.total_seconds()),
            httponly=True,
            secure=s.auth_cookie_secure,
            samesite="strict",
            path="/",
        )
    else:
        out["token"] = token
    return out


@app.post("/api/auth/logout")
def logout(
    response: Response, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)
) -> dict[str, str]:
    revoke_token(db, principal.token)
    audit(db, principal.user, "auth.logout", "user", principal.user.id)
    db.commit()
    response.delete_cookie(get_settings().auth_cookie_name, path="/")
    return {"status": "logged_out"}


@app.get("/api/auth/me")
def me(user: User = Depends(current_user)) -> dict[str, Any]:
    return _user_out(user)


class NewUser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=12, max_length=256)
    role: str = Field(pattern="^(viewer|reviewer|admin)$")


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str | None = Field(None, pattern="^(viewer|reviewer|admin)$")
    is_active: bool | None = None


@app.get("/api/users")
def list_users(
    response: Response,
    page: PageParams = Depends(page_params),
    _: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = paginate(
        select(User), [(User.id, False)], page, lambda q: db.scalars(q).all(), lambda u: [u.id], response
    )
    return [_user_out(u) for u in rows]


@app.post("/api/users", status_code=201)
def add_user(body: NewUser, admin: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    try:
        u = create_user(db, body.username, body.password, body.role, actor=admin)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    return _user_out(u)


@app.patch("/api/users/{user_id}")
def update_user(
    user_id: int,
    body: UserUpdate,
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(404, "user not found")
    if u.id == admin.id and (body.is_active is False or (body.role and body.role != "admin")):
        raise HTTPException(409, "admins cannot demote or deactivate themselves")
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(u, k, v)
    revoked = revoke_user_tokens(db, u.id) if changes else 0  # role changes take effect immediately
    audit(db, admin, "user.updated", "user", u.id, {**changes, "tokens_revoked": revoked})
    db.commit()
    return _user_out(u)


@app.get("/api/audit")
def audit_log(
    response: Response,
    page: PageParams = Depends(page_params),
    action: str | None = None,
    _: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    q = select(AuditEvent)
    if action:
        q = q.where(AuditEvent.action == action)
    rows = paginate(
        q, [(AuditEvent.id, True)], page, lambda st: db.scalars(st).all(), lambda e: [e.id], response
    )
    return [
        {
            "id": e.id,
            "ts": e.ts,
            "actor": e.actor_username,
            "action": e.action,
            "target_type": e.target_type,
            "target_id": e.target_id,
            "details": e.details,
            "hash": e.hash,
        }
        for e in rows
    ]


@app.get("/api/audit/verify")
def audit_verify(_: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    r = verify_audit_chain(db)
    return {"ok": r.ok, "events": r.events, "first_bad_id": r.first_bad_id, "problem": r.problem}


# ------------------------------------------------------------------------- overview --
def _load_results() -> dict[str, Any]:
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


@api.get("/api/overview")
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
    results = _load_results()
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


# ------------------------------------------------------------------------ incidents --
@api.get("/api/incidents")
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


@api.get("/api/incidents/{incident_id}")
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


@api.get("/api/incidents/{incident_id}/logs")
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


@api.get("/api/logs/{log_id}")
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


@api.get("/api/traces/{trace_id}")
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
@api.get("/api/graph")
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


# ------------------------------------------------------------------- investigations --
@api.post("/api/incidents/{incident_id}/investigate", status_code=202)
def investigate(
    incident_id: int, user: User = Depends(require_role("reviewer")), db: Session = Depends(get_db)
) -> dict[str, Any]:
    """Durably enqueue an investigation. One active investigation per incident: a concurrent or repeated
    request returns the existing one (idempotency key + partial unique index)."""
    if db.get(Incident, incident_id) is None:
        raise HTTPException(404, "incident not found")
    inv = start_investigation(db, incident_id, commit=False)
    q = jobs.enqueue(
        db,
        "investigation",
        {"investigation_id": inv.id},
        idempotency_key=f"investigation:incident:{incident_id}",
        max_attempts=get_settings().job_max_attempts,
        requested_by_user_id=user.id,
    )
    if not q.created:
        db.rollback()  # discard the new investigation row; report the one already in flight
        return {
            "investigation_id": q.job.payload["investigation_id"],
            "job_id": q.job.id,
            "status": q.job.status,
            "deduplicated": True,
        }
    audit(
        db,
        user,
        "investigation.requested",
        "incident",
        incident_id,
        {"investigation_id": inv.id, "job_id": q.job.id},
    )
    db.commit()
    INVESTIGATIONS.labels("queued").inc()
    return {"investigation_id": inv.id, "job_id": q.job.id, "status": "queued", "deduplicated": False}


@api.get("/api/investigations")
def list_investigations(
    response: Response, page: PageParams = Depends(page_params), db: Session = Depends(get_db)
):
    rows = paginate(
        select(Investigation),
        [(Investigation.id, True)],
        page,
        lambda st: db.scalars(st).all(),
        lambda i: [i.id],
        response,
    )
    return [ser.investigation(i, with_steps=False) for i in rows]


@api.get("/api/investigations/{inv_id}")
def get_investigation(inv_id: int, db: Session = Depends(get_db)):
    inv = db.get(Investigation, inv_id)
    if inv is None:
        raise HTTPException(404, "investigation not found")
    patches = db.scalars(
        select(Patch).where(Patch.investigation_id == inv_id).order_by(Patch.iteration)
    ).all()
    return {**ser.investigation(inv), "patches": [ser.patch(p) for p in patches]}


def _poll_steps(inv_id: int, after_seq: int) -> tuple[list[dict[str, Any]], str | None]:
    """One synchronous poll: new steps after ``after_seq`` and the terminal status, if any.
    Runs in a worker thread (see ``investigation_events``), never on the event loop."""
    with SessionLocal() as s:
        steps = s.scalars(
            select(InvestigationStep)
            .where(InvestigationStep.investigation_id == inv_id, InvestigationStep.seq > after_seq)
            .order_by(InvestigationStep.seq)
            .limit(200)
        ).all()
        status = s.scalar(select(Investigation.status).where(Investigation.id == inv_id))
        terminal = "missing" if status is None else status if status in ("completed", "failed") else None
        return [ser.step(st) for st in steps], terminal


@api.get("/api/investigations/{inv_id}/events")
async def investigation_events(inv_id: int, request: Request):
    """Server-sent events: one event per investigation step, then a final 'done' event.

    The database is polled through ``asyncio.to_thread``: SQLAlchemy sessions here are synchronous, and
    calling them directly in this async generator would block the event loop (and every other request on
    this worker) for the duration of each query."""

    async def gen():
        last = 0
        while True:
            if await request.is_disconnected():
                return
            steps, terminal = await asyncio.to_thread(_poll_steps, inv_id, last)
            for st in steps:
                last = st["seq"]
                yield {"event": "step", "data": json.dumps(st, default=str)}
            if terminal is not None and len(steps) < 200:
                yield {"event": "done", "data": json.dumps({"status": terminal})}
                return
            await asyncio.sleep(0.5)

    return EventSourceResponse(gen())


# -------------------------------------------------------------------------- patches --
class Decision(BaseModel):
    """The reviewer is the authenticated caller. A ``reviewer`` field in the body is rejected (422)
    rather than ignored, so clients relying on the old spoofable field fail loudly."""

    model_config = ConfigDict(extra="forbid")
    comment: str | None = Field(None, max_length=2000)


@api.get("/api/patches")
def list_patches(response: Response, page: PageParams = Depends(page_params), db: Session = Depends(get_db)):
    rows = paginate(
        select(Patch), [(Patch.id, True)], page, lambda st: db.scalars(st).all(), lambda p: [p.id], response
    )
    return [ser.patch(p) for p in rows]


@api.get("/api/patches/{patch_id}")
def get_patch(patch_id: int, db: Session = Depends(get_db)):
    p = db.get(Patch, patch_id)
    if p is None:
        raise HTTPException(404, "patch not found")
    approvals = db.scalars(select(Approval).where(Approval.patch_id == patch_id)).all()
    return {
        **ser.patch(p, with_log=True),
        "approvals": [
            {
                "decision": a.decision,
                "reviewer": a.reviewer,
                "reviewer_user_id": a.reviewer_user_id,
                "comment": a.comment,
                "created_at": a.created_at,
            }
            for a in approvals
        ],
    }


@api.post("/api/patches/{patch_id}/verify", status_code=202)
def reverify(patch_id: int, user: User = Depends(require_role("reviewer")), db: Session = Depends(get_db)):
    p = db.get(Patch, patch_id)
    if p is None:
        raise HTTPException(404, "patch not found")
    q = jobs.enqueue(
        db,
        "verification",
        {"patch_id": patch_id},
        idempotency_key=f"verification:patch:{patch_id}",
        max_attempts=get_settings().job_max_attempts,
        requested_by_user_id=user.id,
    )
    if q.created:
        audit(db, user, "patch.reverify_requested", "patch", patch_id, {"job_id": q.job.id})
    db.commit()
    return {"status": q.job.status, "job_id": q.job.id, "deduplicated": not q.created}


@api.get("/api/jobs")
def list_jobs(
    response: Response,
    page: PageParams = Depends(page_params),
    status: str | None = None,
    db: Session = Depends(get_db),
):
    q = select(Job)
    if status:
        q = q.where(Job.status == status)
    rows = paginate(q, [(Job.id, True)], page, lambda st: db.scalars(st).all(), lambda j: [j.id], response)
    return [ser.job(j) for j in rows]


@api.get("/api/jobs/{job_id}")
def get_job(job_id: int, db: Session = Depends(get_db)):
    j = db.get(Job, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    return ser.job(j, detail=True)


@api.post("/api/patches/{patch_id}/approve")
def approve(
    patch_id: int,
    body: Decision,
    user: User = Depends(require_role("reviewer")),
    db: Session = Depends(get_db),
):
    try:
        p = decide(db, get_settings().target_repo, patch_id, "approved", user, body.comment)
    except ApprovalForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except ApprovalError as exc:
        db.rollback()
        raise HTTPException(409 if "not found" not in str(exc) else 404, str(exc)) from exc
    return ser.patch(p)


@api.post("/api/patches/{patch_id}/decline")
def decline(
    patch_id: int,
    body: Decision,
    user: User = Depends(require_role("reviewer")),
    db: Session = Depends(get_db),
):
    try:
        p = decide(db, get_settings().target_repo, patch_id, "declined", user, body.comment)
    except ApprovalForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except ApprovalError as exc:
        db.rollback()
        raise HTTPException(409 if "not found" not in str(exc) else 404, str(exc)) from exc
    return ser.patch(p)


# ----------------------------------------------------------------------- evaluation --
@api.get("/api/evaluation")
def evaluation() -> dict[str, Any]:
    results = _load_results()
    if not results:
        raise HTTPException(404, "no experiment results yet: run `make experiments`")
    return results


@api.get("/api/services")
def list_services(response: Response, page: PageParams = Depends(page_params), db: Session = Depends(get_db)):
    rows = paginate(
        select(Service),
        [(Service.name, False)],
        page,
        lambda st: db.scalars(st).all(),
        lambda s: [s.name],
        response,
    )
    return [{"name": s.name, "kind": s.kind, "source_path": s.source_path} for s in rows]


app.include_router(api)

# --------------------------------------------------------------- dashboard (static) --
DIST = REPO_ROOT / "dashboard" / "dist"
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> FileResponse:
        target = DIST / path
        if path and target.is_file() and Path(target).resolve().is_relative_to(DIST.resolve()):
            return FileResponse(target)
        return FileResponse(DIST / "index.html")
