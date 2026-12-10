"""Request authentication and role-based authorization for the API.

Two credential transports, one token type:
* ``Authorization: Bearer rcp_...`` for API clients / CLI (no CSRF exposure);
* the ``rcp_session`` cookie for the dashboard: HttpOnly, SameSite=Strict, Secure. Unsafe methods
  authenticated by cookie must also send ``X-RCP-CSRF: 1``; browsers only allow that custom header
  on same-origin requests or CORS-approved origins, which blocks cross-site request forgery.

Identity is always derived from the credential, never from request bodies.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from rcp.config import get_settings
from rcp.models import User
from rcp.security import ROLE_RANK, audit, has_role, resolve_token
from services.api.deps import get_db

CSRF_HEADER = "x-rcp-csrf"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@dataclass
class Principal:
    user: User
    token: str
    via_cookie: bool


def _extract(request: Request) -> tuple[str | None, bool]:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip(), False
    cookie = request.cookies.get(get_settings().auth_cookie_name)
    return (cookie, True) if cookie else (None, False)


def current_principal(request: Request, db: Session = Depends(get_db)) -> Principal:
    token, via_cookie = _extract(request)
    user = resolve_token(db, token) if token else None
    if user is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "authentication required", headers={"WWW-Authenticate": "Bearer"}
        )
    if via_cookie and request.method not in SAFE_METHODS and request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "missing CSRF header")
    assert token is not None
    return Principal(user, token, via_cookie)


def current_user(principal: Principal = Depends(current_principal)) -> User:
    return principal.user


def require_role(minimum: str) -> Callable[..., User]:
    if minimum not in ROLE_RANK:
        raise ValueError(minimum)

    def dep(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)) -> User:
        if not has_role(user, minimum):
            if request.method not in SAFE_METHODS:  # record denied attempts at state-changing actions
                audit(
                    db,
                    user,
                    "authz.denied",
                    "endpoint",
                    request.url.path[:64],
                    {"method": request.method, "required_role": minimum, "role": user.role},
                )
                db.commit()
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"requires role '{minimum}' or higher")
        return user

    return dep
