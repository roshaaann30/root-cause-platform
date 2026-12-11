"""Authentication, user administration and the audit log."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp import throttle
from rcp.config import get_settings
from rcp.models import (
    AuditEvent,
    User,
)
from rcp.security import (
    AuthError,
    audit,
    authenticate,
    create_user,
    issue_token,
    revoke_token,
    revoke_user_tokens,
    verify_audit_chain,
)
from services.api.auth import Principal, current_principal, current_user, require_role
from services.api.deps import get_db
from services.api.pagination import PageParams, page_params, paginate

# login/logout/me and admin routes carry their own auth dependencies
public = APIRouter()


# ----------------------------------------------------------------------------- auth --
class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    mode: str = Field("cookie", pattern="^(cookie|token)$")


def _user_out(u: User) -> dict[str, Any]:
    return {
        "id": u.id,
        "username": u.username,
        "role": u.role,
        "is_active": u.is_active,
        "created_at": u.created_at,
        "last_login_at": u.last_login_at,
    }


@public.post("/api/auth/login")
def login(
    body: LoginBody, request: Request, response: Response, db: Session = Depends(get_db)
) -> dict[str, Any]:
    s = get_settings()
    ip = request.client.host if request.client else "unknown"
    try:
        throttle.check(db, ip, body.username)  # before hashing: a throttled attempt costs one SELECT
    except throttle.Throttled as exc:
        raise HTTPException(
            429, "too many failed login attempts", headers={"Retry-After": str(exc.retry_after_s)}
        ) from None
    try:
        user = authenticate(db, body.username, body.password)
    except AuthError:
        throttle.record_failure(db, ip, body.username)
        db.commit()  # persist the throttle counters (and, for real accounts, the audit event)
        raise HTTPException(401, "invalid credentials") from None
    throttle.record_success(db, body.username)
    ttl = timedelta(minutes=s.auth_token_ttl_minutes)
    token, row = issue_token(db, user, ttl, label=body.mode)
    audit(db, user, "auth.login", "user", user.id, {"mode": body.mode, "token_id": row.id})
    db.commit()
    out: dict[str, Any] = {"user": _user_out(user), "expires_at": row.expires_at}
    if body.mode == "cookie":
        response.set_cookie(
            s.auth_cookie_name,
            token,
            max_age=int(ttl.total_seconds()),
            httponly=True,
            secure=s.auth_cookie_secure,
            samesite="strict",
            path="/",
        )
    else:
        out["token"] = token
    return out


@public.post("/api/auth/logout")
def logout(
    response: Response, principal: Principal = Depends(current_principal), db: Session = Depends(get_db)
) -> dict[str, str]:
    revoke_token(db, principal.token)
    audit(db, principal.user, "auth.logout", "user", principal.user.id)
    db.commit()
    response.delete_cookie(get_settings().auth_cookie_name, path="/")
    return {"status": "logged_out"}


@public.get("/api/auth/me")
def me(user: User = Depends(current_user)) -> dict[str, Any]:
    return _user_out(user)


class NewUser(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=12, max_length=256)
    role: str = Field(pattern="^(viewer|reviewer|admin)$")


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str | None = Field(None, pattern="^(viewer|reviewer|admin)$")
    is_active: bool | None = None


@public.get("/api/users")
def list_users(
    response: Response,
    page: PageParams = Depends(page_params),
    _: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = paginate(
        select(User), [(User.id, False)], page, lambda q: db.scalars(q).all(), lambda u: [u.id], response
    )
    return [_user_out(u) for u in rows]


@public.post("/api/users", status_code=201)
def add_user(body: NewUser, admin: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    try:
        u = create_user(db, body.username, body.password, body.role, actor=admin)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    return _user_out(u)


@public.patch("/api/users/{user_id}")
def update_user(
    user_id: int,
    body: UserUpdate,
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(404, "user not found")
    if u.id == admin.id and (body.is_active is False or (body.role and body.role != "admin")):
        raise HTTPException(409, "admins cannot demote or deactivate themselves")
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(u, k, v)
    revoked = revoke_user_tokens(db, u.id) if changes else 0  # role changes take effect immediately
    audit(db, admin, "user.updated", "user", u.id, {**changes, "tokens_revoked": revoked})
    db.commit()
    return _user_out(u)


@public.get("/api/audit")
def audit_log(
    response: Response,
    page: PageParams = Depends(page_params),
    action: str | None = None,
    _: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    q = select(AuditEvent)
    if action:
        q = q.where(AuditEvent.action == action)
    rows = paginate(
        q, [(AuditEvent.id, True)], page, lambda st: db.scalars(st).all(), lambda e: [e.id], response
    )
    return [
        {
            "id": e.id,
            "ts": e.ts,
            "actor": e.actor_username,
            "action": e.action,
            "target_type": e.target_type,
            "target_id": e.target_id,
            "details": e.details,
            "hash": e.hash,
        }
        for e in rows
    ]


@public.get("/api/audit/verify")
def audit_verify(_: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    r = verify_audit_chain(db)
    return {"ok": r.ok, "events": r.events, "first_bad_id": r.first_bad_id, "problem": r.problem}
