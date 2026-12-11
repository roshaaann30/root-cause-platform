"""Approving a patch is one database transaction; creating the staging branch is a separate, idempotent
job. No crash between the two can leave a branch without an approval, or an approval without a branch."""

from __future__ import annotations

import subprocess

import pytest
from sqlalchemy import select

from rcp.models import Approval, Incident, Investigation, Job, Patch

pytestmark = pytest.mark.xfail(strict=True, reason="approval creates the git branch before the DB commit")


def _branches(repo) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "staging/*", "--format=%(refname:short)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.split()


@pytest.fixture
def verified_patch(db, tmp_repo):
    from datetime import UTC, datetime

    repo, bad = tmp_repo
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    inc = Incident(title="t", started_at=datetime.now(UTC))
    db.add(inc)
    db.flush()
    inv = Investigation(incident_id=inc.id, provider="offline", status="completed")
    db.add(inv)
    db.flush()
    p = Patch(
        investigation_id=inv.id,
        incident_id=inc.id,
        diff=diff,
        rationale="revert",
        base_commit=bad,
        status="verified",
        files=["shopapp/payments/pricing.py"],
    )
    db.add(p)
    db.commit()
    return repo, p


def _reviewer(db, users):
    from rcp.models import User

    return db.scalar(select(User).where(User.username == users["reviewer"][0]))


def test_failed_commit_leaves_no_staging_branch(db, users, verified_patch, monkeypatch):
    from services.verification.approval import decide

    repo, p = verified_patch

    def boom():
        raise RuntimeError("database went away")

    monkeypatch.setattr(db, "commit", boom)
    with pytest.raises(RuntimeError):
        decide(db, repo, p.id, "approved", _reviewer(db, users), None)
    assert _branches(repo) == [], "the branch exists although the approval was never recorded"


def test_promotion_job_is_idempotent_and_survives_a_crash(db, users, verified_patch, monkeypatch):
    from rcp.config import get_settings
    from services import worker
    from services.verification import approval
    from services.verification.approval import decide

    repo, p = verified_patch
    monkeypatch.setattr(get_settings(), "target_repo", repo)
    decide(db, repo, p.id, "approved", _reviewer(db, users), "lgtm")
    db.expire_all()
    assert db.get(Patch, p.id).status == "approved"
    assert db.scalar(select(Approval).where(Approval.patch_id == p.id)) is not None
    job = db.scalar(select(Job).where(Job.kind == "promote_patch"))
    assert job is not None and job.payload == {"patch_id": p.id}
    assert _branches(repo) == [], "branch creation is deferred to the job"

    # crash after the branch was created but before the job recorded it
    real = approval.record_promotion
    monkeypatch.setattr(
        approval, "record_promotion", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash"))
    )
    with pytest.raises(RuntimeError):
        worker.handle_promote_patch(job)
    assert len(_branches(repo)) == 1
    monkeypatch.setattr(approval, "record_promotion", real)
    worker.handle_promote_patch(job)  # retry: reuses the branch, does not fail or duplicate it
    worker.handle_promote_patch(job)  # and again
    db.expire_all()
    assert _branches(repo) == [db.get(Patch, p.id).staging_branch]
