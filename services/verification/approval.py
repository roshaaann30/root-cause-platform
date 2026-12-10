"""Human approval gate. Approval never touches the production branch or working tree: it
commits the verified patch onto a new ``staging/*`` branch via a temporary git worktree."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp.models import Approval, Incident, Patch, User
from rcp.security import audit, has_role


class ApprovalError(RuntimeError):
    pass


def _git(repo: Path, *args: str, input_: str | None = None) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, input=input_)
    if r.returncode != 0:
        raise ApprovalError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def promote_to_staging(repo: Path, patch: Patch, reviewer: str) -> str:
    branch = f"staging/incident-{patch.incident_id}-patch-{patch.id}"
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
            f"{patch.rationale}\n\nVerified-in-sandbox: yes\nApproved-by: {reviewer} (authenticated)",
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


class ApprovalForbidden(ApprovalError):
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
        raise ApprovalError("patch not found")
    if decision not in ("approved", "declined"):
        raise ApprovalError("decision must be 'approved' or 'declined'")
    if decision == "approved" and patch.status != "verified":
        raise ApprovalError(f"only sandbox-verified patches can be approved (status is {patch.status})")
    if patch.status in ("approved", "declined"):
        raise ApprovalError(f"patch already {patch.status}")
    if decision == "approved":
        patch.staging_branch = promote_to_staging(repo, patch, reviewer.username)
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
            "staging_branch": patch.staging_branch,
            "comment": comment,
            "diff_sha256": hashlib.sha256(patch.diff.encode()).hexdigest(),
        },
    )
    session.commit()
    return patch
