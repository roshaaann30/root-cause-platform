"""Patches, verification jobs and the human approval decision."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp import jobs
from rcp.config import get_settings
from rcp.models import (
    Approval,
    Job,
    Patch,
    User,
)
from rcp.security import (
    audit,
)
from services.api import serializers as ser
from services.api.auth import current_user, require_role
from services.api.deps import get_db
from services.api.pagination import PageParams, page_params, paginate
from services.verification.approval import decide

router = APIRouter(dependencies=[Depends(current_user)])


# -------------------------------------------------------------------------- patches --
class Decision(BaseModel):
    """The reviewer is the authenticated caller. A ``reviewer`` field in the body is rejected (422)
    rather than ignored, so clients relying on the old spoofable field fail loudly."""

    model_config = ConfigDict(extra="forbid")
    comment: str | None = Field(None, max_length=2000)


@router.get("/api/patches")
def list_patches(response: Response, page: PageParams = Depends(page_params), db: Session = Depends(get_db)):
    rows = paginate(
        select(Patch), [(Patch.id, True)], page, lambda st: db.scalars(st).all(), lambda p: [p.id], response
    )
    return [ser.patch(p) for p in rows]


@router.get("/api/patches/{patch_id}")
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


@router.post("/api/patches/{patch_id}/verify", status_code=202)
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


@router.get("/api/jobs")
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


@router.get("/api/jobs/{job_id}")
def get_job(job_id: int, db: Session = Depends(get_db)):
    j = db.get(Job, job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    return ser.job(j, detail=True)


@router.post("/api/patches/{patch_id}/approve")
def approve(
    patch_id: int,
    body: Decision,
    user: User = Depends(require_role("reviewer")),
    db: Session = Depends(get_db),
):
    # typed errors (forbidden / not found / conflict) are mapped to status codes in main.domain_error
    p = decide(db, get_settings().target_repo, patch_id, "approved", user, body.comment)
    return ser.patch(p)


@router.post("/api/patches/{patch_id}/decline")
def decline(
    patch_id: int,
    body: Decision,
    user: User = Depends(require_role("reviewer")),
    db: Session = Depends(get_db),
):
    # typed errors (forbidden / not found / conflict) are mapped to status codes in main.domain_error
    p = decide(db, get_settings().target_repo, patch_id, "declined", user, body.comment)
    return ser.patch(p)
