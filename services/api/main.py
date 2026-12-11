"""Platform REST API (FastAPI): app assembly, middleware, health/metrics, error mapping.

Endpoints live in domain routers under ``services/api/routers/``. Domain code raises the typed errors of
``rcp.errors``; ``domain_error`` below is the only place they become HTTP status codes."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp import jobs
from rcp.config import REPO_ROOT, get_settings
from rcp.db import SessionLocal
from rcp.errors import DomainError
from rcp.logging import configure_logging, get_logger
from rcp.partitions import stats as partition_stats
from services.api.deps import get_db
from services.api.metrics import HTTP_LATENCY, HTTP_REQUESTS, JOBS, PARTITION_BYTES, PARTITION_ROWS
from services.api.routers import auth, evaluation, incidents, investigations, overview, patches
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


@app.exception_handler(DomainError)
async def domain_error(_request: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


for _module in (auth, overview, incidents, investigations, patches, evaluation):
    app.include_router(getattr(_module, "router", None) or _module.public)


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
