"""Full Definition-of-Done scenario against the real running services (slow, needs free ports 8101-8105).

Run with:  pytest -m e2e tests/e2e
"""

import secrets
import subprocess

import pytest

from rcp.config import get_settings
from rcp.db import session_scope
from rcp.models import Incident, Investigation, Patch, User
from rcp.security import create_user
from services.orchestrator import ingest_and_detect, investigate, simulate
from services.verification.approval import decide

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


def test_bad_deploy_is_detected_diagnosed_fixed_and_staged(monkeypatch, tmp_path):
    s = get_settings()
    monkeypatch.setattr(s, "target_repo", tmp_path / "target_repo")
    monkeypatch.setattr(s, "telemetry_dir", tmp_path / "telemetry")
    monkeypatch.setattr(s, "fault_config_path", tmp_path / "runtime" / "faults.json")
    gt, tdir = simulate("payments-bad-deploy", baseline_s=30, fault_s=25, rps=25)
    res = ingest_and_detect(tdir)
    with session_scope() as db:
        matched = [i for i in (db.get(Incident, x) for x in res.incidents) if i.injection_id]
        assert matched, "the injected fault must open an incident"
        inc_id = matched[0].id

    inv_id = investigate(inc_id)
    prod_head = subprocess.run(
        ["git", "-C", str(s.target_repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    with session_scope() as db:
        inv = db.get(Investigation, inv_id)
        assert inv.status == "completed"
        assert inv.report["suspected_service"] == gt.root_cause == "payments"
        assert gt.commit_hash in inv.report["commit_hashes"]
        patch = db.query(Patch).filter_by(investigation_id=inv_id, status="verified").one()
        reviewer = db.query(User).filter_by(username="e2e-reviewer").one_or_none() or create_user(
            db, "e2e-reviewer", secrets.token_urlsafe(18), "reviewer"
        )
        decide(db, s.target_repo, patch.id, "approved", reviewer, None)
        from services.verification.approval import promote

        branch = promote(db, s.target_repo, patch.id)  # what the promote_patch job does

    # approval created a staging branch; production HEAD and working tree are untouched
    after = subprocess.run(
        ["git", "-C", str(s.target_repo), "rev-parse", "HEAD"], capture_output=True, text=True
    )
    assert after.stdout.strip() == prod_head
    assert (
        subprocess.run(
            ["git", "-C", str(s.target_repo), "status", "--porcelain"], capture_output=True, text=True
        ).stdout.strip()
        == ""
    )
    log = subprocess.run(
        ["git", "-C", str(s.target_repo), "log", "-1", "--format=%B", branch], capture_output=True, text=True
    ).stdout
    assert "Approved-by: e2e-reviewer (authenticated)" in log
