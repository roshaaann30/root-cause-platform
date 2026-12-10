"""Authentication, role-based authorization, reviewer identity and the audit trail."""

from __future__ import annotations

import subprocess
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from rcp.config import get_settings
from rcp.models import Approval, AuditEvent, Incident, Investigation, Patch, User
from rcp.security import MAX_FAILED_LOGINS, issue_token, verify_audit_chain
from tests.helpers import USING_POSTGRES, bearer


@pytest.fixture
def verified_patch(db, tmp_repo, monkeypatch):
    repo, bad = tmp_repo
    monkeypatch.setattr(get_settings(), "target_repo", repo)
    revert = subprocess.run(
        ["git", "-C", str(repo), "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    inc = Incident(title="payments errors", started_at=datetime.now(UTC))
    db.add(inc)
    db.flush()
    inv = Investigation(incident_id=inc.id, provider="offline-heuristic", status="completed")
    db.add(inv)
    db.flush()
    p = Patch(
        investigation_id=inv.id,
        incident_id=inc.id,
        files=["shopapp/payments/pricing.py"],
        diff=revert,
        rationale="revert",
        base_commit=bad,
        status="verified",
    )
    db.add(p)
    db.commit()
    return p.id


# ------------------------------------------------------------------- authentication --
def test_health_is_public_everything_else_requires_auth(client):
    assert client.get("/api/health").status_code == 200
    for path in (
        "/api/incidents",
        "/api/overview",
        "/api/patches",
        "/api/investigations",
        "/api/graph",
        "/api/auth/me",
        "/api/users",
        "/api/audit",
    ):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/patches/1/approve", json={}).status_code == 401
    assert client.post("/api/incidents/1/investigate").status_code == 401


def test_bad_credentials_and_bad_tokens_are_rejected(client, users):
    name, _ = users["reviewer"]
    assert (
        client.post("/api/auth/login", json={"username": name, "password": "wrong-password!"}).status_code
        == 401
    )
    assert (
        client.post("/api/auth/login", json={"username": "nobody-here", "password": "x" * 12}).status_code
        == 401
    )
    for header in ("Bearer rcp_forged", "Bearer ", "Basic abc", "Bearer " + "rcp_" + "a" * 43):
        assert client.get("/api/incidents", headers={"Authorization": header}).status_code == 401


def test_expired_and_revoked_tokens_are_rejected(client, users, db, auth):
    user = db.scalar(select(User).where(User.username == users["viewer"][0]))
    token, _ = issue_token(db, user, timedelta(seconds=-1))
    db.commit()
    assert client.get("/api/incidents", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    h = auth["viewer"]
    assert client.get("/api/auth/me", headers=h).status_code == 200
    assert client.post("/api/auth/logout", headers=h).status_code == 200
    assert client.get("/api/auth/me", headers=h).status_code == 401


def test_account_lockout_after_repeated_failures(client, users):
    name, pw = users["viewer"]
    for _ in range(MAX_FAILED_LOGINS):
        client.post("/api/auth/login", json={"username": name, "password": "not-the-password"})
    r = client.post("/api/auth/login", json={"username": name, "password": pw, "mode": "token"})
    assert r.status_code == 401  # correct password is refused while locked


def test_deactivated_user_loses_access_immediately(client, auth, users, db):
    reviewer_id = db.scalar(select(User.id).where(User.username == users["reviewer"][0]))
    r = client.patch(f"/api/users/{reviewer_id}", json={"is_active": False}, headers=auth["admin"])
    assert r.status_code == 200
    assert client.get("/api/incidents", headers=auth["reviewer"]).status_code == 401


def test_cookie_session_requires_csrf_header_for_writes(client, users, verified_patch):
    name, pw = users["reviewer"]
    r = client.post("/api/auth/login", json={"username": name, "password": pw})
    assert r.status_code == 200 and "token" not in r.json()
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/incidents").status_code == 200
    assert client.post(f"/api/patches/{verified_patch}/decline", json={}).status_code == 403  # no CSRF header
    ok = client.post(f"/api/patches/{verified_patch}/decline", json={}, headers={"X-RCP-CSRF": "1"})
    assert ok.status_code == 200, ok.text


# -------------------------------------------------------------------- authorization --
def test_viewer_can_read_but_not_act(client, auth, verified_patch, db):
    h = auth["viewer"]
    assert client.get("/api/incidents", headers=h).status_code == 200
    assert client.post(f"/api/patches/{verified_patch}/approve", json={}, headers=h).status_code == 403
    assert client.post("/api/incidents/1/investigate", headers=h).status_code == 403
    assert client.post(f"/api/patches/{verified_patch}/verify", headers=h).status_code == 403
    assert client.get("/api/users", headers=h).status_code == 403
    denied = db.scalars(select(AuditEvent).where(AuditEvent.action == "authz.denied")).all()
    assert len(denied) >= 3 and all(e.actor_username == "t-viewer" for e in denied)


def test_only_admins_manage_users(client, auth):
    body = {"username": "new-reviewer", "password": "a-long-password-1", "role": "reviewer"}
    assert client.post("/api/users", json=body, headers=auth["reviewer"]).status_code == 403
    assert client.post("/api/users", json=body, headers=auth["admin"]).status_code in (201, 422)
    weak = {**body, "username": "weak", "password": "short"}
    assert client.post("/api/users", json=weak, headers=auth["admin"]).status_code == 422
    escalate = {"role": "admin"}
    assert client.patch("/api/users/1", json=escalate, headers=auth["reviewer"]).status_code == 403


# ---------------------------------------------------------------- reviewer identity --
def test_reviewer_name_in_body_is_rejected_not_trusted(client, auth, verified_patch):
    r = client.post(
        f"/api/patches/{verified_patch}/approve",
        json={"reviewer": "ceo", "comment": "lgtm"},
        headers=auth["reviewer"],
    )
    assert r.status_code == 422


def test_approval_records_authenticated_identity_and_audit_event(client, auth, users, verified_patch, db):
    r = client.post(
        f"/api/patches/{verified_patch}/approve", json={"comment": "lgtm"}, headers=auth["reviewer"]
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved" and r.json()["staging_branch"].startswith("staging/")
    db.expire_all()
    a = db.scalar(select(Approval).where(Approval.patch_id == verified_patch))
    reviewer = db.scalar(select(User).where(User.username == users["reviewer"][0]))
    assert a.reviewer == reviewer.username and a.reviewer_user_id == reviewer.id
    ev = db.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "patch.approved", AuditEvent.target_id == str(verified_patch)
        )
    )
    assert ev is not None and ev.actor_user_id == reviewer.id and len(ev.details["diff_sha256"]) == 64
    assert (
        client.post(f"/api/patches/{verified_patch}/approve", json={}, headers=auth["admin"]).status_code
        == 409
    )
    assert verify_audit_chain(db).ok


# ------------------------------------------------------------------------- audit log --
def test_audit_chain_detects_modification_and_deletion(client, auth, db):
    client.get("/api/auth/me", headers=auth["admin"])
    assert verify_audit_chain(db).ok
    if USING_POSTGRES:
        # the database itself refuses: tampering requires dropping the trigger first
        with pytest.raises(Exception, match="append-only"):
            db.execute(
                text("UPDATE audit_events SET action = 'x' WHERE id = (SELECT min(id) FROM audit_events)")
            )
        db.rollback()
        with pytest.raises(Exception, match="append-only"):
            db.execute(text("DELETE FROM audit_events"))
        db.rollback()
        db.execute(text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_append_only"))
    target = db.scalar(select(AuditEvent.id).order_by(AuditEvent.id.desc()).offset(1).limit(1))
    db.execute(text("UPDATE audit_events SET details = '{\"forged\": true}' WHERE id = :i"), {"i": target})
    report = verify_audit_chain(db)
    assert not report.ok and report.first_bad_id == target
    db.rollback()
    if USING_POSTGRES:
        db.execute(text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_append_only"))
    db.execute(text("DELETE FROM audit_events WHERE id = :i"), {"i": target})
    assert not verify_audit_chain(db).ok
    db.rollback()


@pytest.mark.postgres
def test_approvals_are_append_only_in_postgres(db, verified_patch, users):
    reviewer = db.scalar(select(User).where(User.username == users["reviewer"][0]))
    db.add(
        Approval(
            patch_id=verified_patch,
            decision="declined",
            reviewer=reviewer.username,
            reviewer_user_id=reviewer.id,
        )
    )
    db.commit()
    with pytest.raises(Exception, match="append-only"):
        db.execute(text("UPDATE approvals SET reviewer = 'someone-else'"))
    db.rollback()


@pytest.mark.postgres
def test_concurrent_approvals_only_one_wins(client, users, verified_patch):
    """SELECT ... FOR UPDATE on the patch row: two reviewers racing cannot both approve."""
    headers = [bearer(client, users["reviewer"]), bearer(client, users["admin"])]
    results: list[int] = []
    barrier = threading.Barrier(2)

    def go(h):
        from fastapi.testclient import TestClient

        from services.api.main import app

        c = TestClient(app)
        barrier.wait()
        results.append(c.post(f"/api/patches/{verified_patch}/approve", json={}, headers=h).status_code)

    threads = [threading.Thread(target=go, args=(h,)) for h in headers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200, 409]
