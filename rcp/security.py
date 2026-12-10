"""Authentication primitives, role model and the hash-chained audit log.

Design
------
* Passwords: scrypt (stdlib ``hashlib.scrypt``), per-user 16-byte salt, N=2^15 r=8 p=1, encoded as
  ``scrypt$N$r$p$salt$hash``. Verification is constant-time; unknown users cost the same as
  wrong passwords (no username enumeration by timing).
* Tokens: 256-bit random opaque strings (``rcp_...``). Only their SHA-256 is stored; tokens expire
  and can be revoked individually or per user. No static or default credentials exist.
* Lockout: 10 consecutive failures lock an account for 15 minutes.
* Roles are ordered: viewer < reviewer < admin.
* Audit log: each event stores ``prev_hash`` and ``hash = sha256(prev_hash + canonical_json)``.
  Appends are serialized with a PostgreSQL advisory lock inside the caller's transaction, so the
  event commits or rolls back together with the action it records.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from rcp.models import ApiToken, AuditEvent, User

ROLES = ("viewer", "reviewer", "admin")
ROLE_RANK = {r: i for i, r in enumerate(ROLES)}
MIN_PASSWORD_LENGTH = 12
MAX_FAILED_LOGINS = 10
LOCKOUT = timedelta(minutes=15)
GENESIS_HASH = "0" * 64
_AUDIT_LOCK_KEY = 0x52435041  # "RCPA": pg_advisory_xact_lock key serializing audit appends

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1
_MAXMEM = 64 * 1024 * 1024


class AuthError(Exception):
    pass


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, maxmem=_MAXMEM
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, n, r, p, salt, digest = encoded.split("$")
        if algo != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(
            password.encode(),
            salt=_unb64(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=_MAXMEM,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# A real hash of a random password, used to burn the same CPU when the user does not exist.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def has_role(user: User, minimum: str) -> bool:
    return user.is_active and ROLE_RANK.get(user.role, -1) >= ROLE_RANK[minimum]


def create_user(
    session: Session, username: str, password: str, role: str, *, actor: User | None = None
) -> User:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if (
        not username
        or len(username) > 64
        or not username.replace("-", "").replace("_", "").replace(".", "").isalnum()
    ):
        raise ValueError("username must be 1-64 characters of letters, digits, '.', '-' or '_'")
    if session.scalar(select(User).where(User.username == username)) is not None:
        raise ValueError(f"user {username!r} already exists")
    user = User(username=username, password_hash=hash_password(password), role=role, is_active=True)
    session.add(user)
    session.flush()
    audit(session, actor, "user.created", "user", user.id, {"username": username, "role": role})
    return user


def authenticate(session: Session, username: str, password: str) -> User:
    now = datetime.now(UTC)
    user = session.scalar(select(User).where(User.username == username).with_for_update())
    if user is None:
        verify_password(password, _DUMMY_HASH)
        audit(
            session, None, "auth.login_failed", "user", None, {"username": username[:64], "reason": "unknown"}
        )
        raise AuthError("invalid credentials")
    if user.locked_until is not None and _aware(user.locked_until) > now:
        audit(session, None, "auth.login_failed", "user", user.id, {"username": username, "reason": "locked"})
        raise AuthError("invalid credentials")
    if not verify_password(password, user.password_hash) or not user.is_active:
        user.failed_logins += 1
        reason = "inactive" if user.is_active is False else "bad_password"
        if user.failed_logins >= MAX_FAILED_LOGINS:
            user.locked_until = now + LOCKOUT
            user.failed_logins = 0
            reason = "locked_now"
        audit(session, None, "auth.login_failed", "user", user.id, {"username": username, "reason": reason})
        raise AuthError("invalid credentials")
    user.failed_logins, user.locked_until, user.last_login_at = 0, None, now
    return user


def issue_token(
    session: Session, user: User, ttl: timedelta, label: str | None = None
) -> tuple[str, ApiToken]:
    token = "rcp_" + secrets.token_urlsafe(32)
    row = ApiToken(
        user_id=user.id, token_hash=token_digest(token), expires_at=datetime.now(UTC) + ttl, label=label
    )
    session.add(row)
    session.flush()
    return token, row


def resolve_token(session: Session, token: str) -> User | None:
    if not token or not token.startswith("rcp_") or len(token) > 128:
        return None
    row = session.scalar(select(ApiToken).where(ApiToken.token_hash == token_digest(token)))
    if row is None or row.revoked_at is not None or _aware(row.expires_at) <= datetime.now(UTC):
        return None
    user = session.get(User, row.user_id)
    if user is None or not user.is_active:
        return None
    return user


def revoke_token(session: Session, token: str) -> None:
    session.execute(
        update(ApiToken)
        .where(ApiToken.token_hash == token_digest(token), ApiToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )


def revoke_user_tokens(session: Session, user_id: int) -> int:
    res = session.execute(
        update(ApiToken)
        .where(ApiToken.user_id == user_id, ApiToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    return int(getattr(res, "rowcount", 0) or 0)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


# --------------------------------------------------------------------------------- audit --
def _canonical(
    ts: datetime,
    actor_id: int | None,
    actor_name: str | None,
    action: str,
    target_type: str | None,
    target_id: str | None,
    details: dict[str, Any],
) -> str:
    return json.dumps(
        {
            "ts": _aware(ts).astimezone(UTC).isoformat(timespec="microseconds"),
            "actor_user_id": actor_id,
            "actor_username": actor_name,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "details": details,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _event_hash(prev: str, canonical: str) -> str:
    return hashlib.sha256((prev + canonical).encode()).hexdigest()


def audit(
    session: Session,
    actor: User | None,
    action: str,
    target_type: str | None = None,
    target_id: int | str | None = None,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append an audit event in the caller's transaction (commits/rolls back with the action)."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _AUDIT_LOCK_KEY})
    prev = session.scalar(select(AuditEvent.hash).order_by(AuditEvent.id.desc()).limit(1)) or GENESIS_HASH
    ts = datetime.now(UTC)
    details = json.loads(json.dumps(details or {}, default=str))
    tid = None if target_id is None else str(target_id)
    canonical = _canonical(
        ts, actor.id if actor else None, actor.username if actor else None, action, target_type, tid, details
    )
    ev = AuditEvent(
        ts=ts,
        actor_user_id=actor.id if actor else None,
        actor_username=actor.username if actor else None,
        action=action,
        target_type=target_type,
        target_id=tid,
        details=details,
        prev_hash=prev,
        hash=_event_hash(prev, canonical),
    )
    session.add(ev)
    session.flush()
    return ev


@dataclass
class ChainReport:
    ok: bool
    events: int
    first_bad_id: int | None = None
    problem: str | None = None


def verify_audit_chain(session: Session) -> ChainReport:
    prev, n = GENESIS_HASH, 0
    for ev in session.scalars(select(AuditEvent).order_by(AuditEvent.id)):
        n += 1
        if ev.prev_hash != prev:
            return ChainReport(
                False, n, ev.id, "prev_hash does not match the preceding event (row removed or reordered)"
            )
        canonical = _canonical(
            ev.ts, ev.actor_user_id, ev.actor_username, ev.action, ev.target_type, ev.target_id, ev.details
        )
        if _event_hash(prev, canonical) != ev.hash:
            return ChainReport(False, n, ev.id, "event content does not match its hash (row modified)")
        prev = ev.hash
    return ChainReport(True, n)
