"""Login abuse: failed attempts must be cheap to reject, must not lock real users out, and must not
serialize the whole platform on the audit lock."""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from rcp.models import AuditEvent

pytestmark = pytest.mark.xfail(strict=True, reason="login DoS: no throttling, hard lockout, global lock")


def _login(client, username, password, mode="token"):
    return client.post("/api/auth/login", json={"username": username, "password": password, "mode": mode})


def _audit_count(db) -> int:
    db.expire_all()
    return int(db.scalar(select(func.count()).select_from(AuditEvent)))


def test_failed_logins_delay_but_never_lock_the_account(client, users, monkeypatch):
    name, pw = users["viewer"]
    for _ in range(10):
        assert _login(client, name, "not-the-password").status_code in (401, 429)
    r = _login(client, name, pw)
    assert r.status_code == 429, "after repeated failures the username is throttled (progressive delay)"
    assert int(r.headers["Retry-After"]) >= 1
    # the delay is bounded: once it has passed, the real user gets in (no 15-minute hard lockout)
    import rcp.throttle as throttle

    real_now = throttle.utcnow
    monkeypatch.setattr(throttle, "utcnow", lambda: real_now() + timedelta(minutes=2))
    assert _login(client, name, pw).status_code == 200


def test_unknown_user_failures_write_no_audit_event(client, db):
    before = _audit_count(db)
    for i in range(3):
        assert _login(client, f"nobody-{i}", "whatever-password").status_code == 401
    assert _audit_count(db) == before, "unknown-user failures must not take the global audit lock"


def test_throttled_attempts_do_not_run_scrypt(client, monkeypatch):
    calls = {"n": 0}
    real = hashlib.scrypt

    def counting(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(hashlib, "scrypt", counting)
    codes = [_login(client, f"spray-{i}", "guess-password-1").status_code for i in range(40)]
    assert 429 in codes, "password spraying from one address must be throttled per IP"
    first_429 = codes.index(429)
    n_at_first_429 = calls["n"]
    assert all(c == 429 for c in codes[first_429:])
    assert calls["n"] == n_at_first_429, "a throttled attempt must be rejected before hashing"
    assert first_429 <= 15
