"""Investigations: enqueueing, listing and the live event stream."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from sse_starlette.sse import EventSourceResponse

from rcp import jobs
from rcp.config import get_settings
from rcp.db import SessionLocal
from rcp.models import (
    Incident,
    Investigation,
    InvestigationStep,
    Patch,
    User,
)
from rcp.security import (
    audit,
)
from services.api import serializers as ser
from services.api.auth import current_user, require_role
from services.api.deps import get_db
from services.api.metrics import INVESTIGATIONS
from services.api.pagination import PageParams, page_params, paginate
from services.investigation.agent import start_investigation

router = APIRouter(dependencies=[Depends(current_user)])


# ------------------------------------------------------------------- investigations --
@router.post("/api/incidents/{incident_id}/investigate", status_code=202)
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


@router.get("/api/investigations")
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


@router.get("/api/investigations/{inv_id}")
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


@router.get("/api/investigations/{inv_id}/events")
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
