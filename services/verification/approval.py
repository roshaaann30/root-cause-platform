"""Human approval gate. Approval never touches the production branch or working tree: the verified
patch is committed onto a new ``staging/*`` branch via a temporary git worktree.

Atomicity (outbox pattern)
--------------------------
A git branch and a database row cannot be written in one transaction. The old code created the branch
and then committed the approval, so a failed commit left a branch that no approval stands behind.

Now ``decide()`` writes only to the database, in one transaction: the decision, the audit event and a
``promote_patch`` job (the jobs table is the outbox). The worker then runs ``promote()``, which is
idempotent: the branch name is deterministic, and an existing branch is reused if its commit carries
this patch's ``Patch-Id`` trailer and sits on the patch's base commit. A crash after the branch was
created but before ``record_promotion`` committed is therefore repaired by the job's retry.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp.errors import Conflict, DomainError, Forbidden, InvalidInput, NotFound
from rcp.models import Approval, Incident, Patch, User
from rcp.security import audit, has_role


class ApprovalError(DomainError):
    """Base of approval failures. Git failures while promoting are plain ApprovalError (status 400 is
    never reached: promotion runs in a worker job, not in a request)."""


class PatchNotFound(ApprovalError, NotFound):
    pass


class ApprovalConflict(ApprovalError, Conflict):
    pass


def _git(repo: Path, *args: str, input_: str | None = None) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, input=input_)
    if r.returncode != 0:
        raise ApprovalError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def branch_name(patch: Patch) -> str:
    return f"staging/incident-{patch.incident_id}-patch-{patch.id}"


def _existing_promotion(repo: Path, patch: Patch, branch: str) -> bool:
    """True if ``branch`` already holds this patch's promotion commit; ApprovalError if it holds anything
    else (never overwrite a branch someone else made)."""
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return False
    body = _git(repo, "log", "-1", "--format=%B", branch)
    parent = _git(repo, "rev-parse", f"{branch}^").strip()
    if f"Patch-Id: {patch.id}" in body and parent == patch.base_commit:
        return True
    raise ApprovalError(f"branch {branch} exists and is not this patch's promotion")


def promote_to_staging(repo: Path, patch: Patch, reviewer: str) -> str:
    """Create (or find) the staging branch for an approved patch. Idempotent."""
    branch = branch_name(patch)
    if _existing_promotion(repo, patch, branch):
        return branch
    tmp = Path(tempfile.mkdtemp(prefix="rcp-stage-"))
    wt = tmp / "wt"
    try:
        _git(repo, "worktree", "add", "-q", "-b", branch, str(wt), patch.base_commit)
        r = subprocess.run(
            ["git", "apply", "-p1", "-"], cwd=wt, input=patch.diff, capture_output=True, text=True
        )
        if r.returncode != 0:
            raise ApprovalError(f"patch no longer applies: {r.stderr[:300]}")
        _git(wt, "add", "-A")
        _git(
            wt,
            "-c",
            "user.name=RCP Platform",
            "-c",
            "user.email=rcp@localhost",
            "commit",
            "-q",
            "-m",
            f"fix: automated remediation for incident {patch.incident_id} (patch {patch.id})\n\n"
            f"{patch.rationale}\n\nVerified-in-sandbox: yes\nApproved-by: {reviewer} (authenticated)\n"
            f"Patch-Id: {patch.id}",
        )
        return branch
    except ApprovalError:
        subprocess.run(["git", "-C", str(repo), "branch", "-D", branch], capture_output=True)
        raise
    finally:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True
        )
        shutil.rmtree(tmp, ignore_errors=True)


def record_promotion(session: Session, patch: Patch, branch: str) -> None:
    patch.staging_branch = branch
    audit(session, None, "patch.promoted", "patch", patch.id, {"staging_branch": branch})
    session.commit()


def promote(session: Session, repo: Path, patch_id: int) -> str:
    """Body of the ``promote_patch`` job."""
    patch = session.scalar(select(Patch).where(Patch.id == patch_id).with_for_update())
    if patch is None or patch.status != "approved":
        raise ApprovalError(f"patch {patch_id} is not approved")
    if patch.staging_branch:
        return patch.staging_branch
    approval = session.scalar(
        select(Approval)
        .where(Approval.patch_id == patch_id, Approval.decision == "approved")
        .order_by(Approval.id.desc())
    )
    branch = promote_to_staging(repo, patch, approval.reviewer if approval else "unknown")
    record_promotion(session, patch, branch)
    return branch


class ApprovalForbidden(ApprovalError, Forbidden):
    pass


class InvalidDecision(ApprovalError, InvalidInput):
    pass


def decide(
    session: Session, repo: Path, patch_id: int, decision: str, reviewer: User, comment: str | None
) -> Patch:
    """Record a human decision. ``reviewer`` must be the *authenticated* user; the patch row is locked
    (SELECT ... FOR UPDATE) so two concurrent decisions cannot both succeed."""
    if not has_role(reviewer, "reviewer"):
        raise ApprovalForbidden("only active reviewers or admins can decide on patches")
    patch = session.scalar(select(Patch).where(Patch.id == patch_id).with_for_update())
    if patch is None:
        raise PatchNotFound("patch not found")
    if decision not in ("approved", "declined"):
        raise InvalidDecision("decision must be 'approved' or 'declined'")
    if decision == "approved" and patch.status != "verified":
        raise ApprovalConflict(f"only sandbox-verified patches can be approved (status is {patch.status})")
    if patch.status in ("approved", "declined"):
        raise ApprovalConflict(f"patch already {patch.status}")
    if decision == "approved":
        from rcp import jobs

        # outbox: the branch is created by an idempotent job enqueued in *this* transaction
        jobs.enqueue(
            session, "promote_patch", {"patch_id": patch.id}, idempotency_key=f"promote:patch:{patch.id}"
        )
        inc = session.get(Incident, patch.incident_id)
        if inc is not None:
            inc.status = "resolved"
            inc.resolved_at = datetime.now(UTC)
    patch.status = decision
    session.add(
        Approval(
            patch_id=patch.id,
            decision=decision,
            reviewer=reviewer.username,
            reviewer_user_id=reviewer.id,
            comment=comment,
        )
    )
    audit(
        session,
        reviewer,
        f"patch.{decision}",
        "patch",
        patch.id,
        {
            "incident_id": patch.incident_id,
            "comment": comment,
            "diff_sha256": hashlib.sha256(patch.diff.encode()).hexdigest(),
        },
    )
    session.commit()
    return patch
