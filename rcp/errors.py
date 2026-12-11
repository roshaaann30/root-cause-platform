"""Domain error hierarchy. Code below the HTTP layer raises these; the API maps them to status codes by
type in one exception handler (``services/api/main.py``), so no endpoint inspects message text."""

from __future__ import annotations


class DomainError(Exception):
    """Base class. ``status`` is the HTTP status the API answers with."""

    status = 400


class NotFound(DomainError):
    status = 404


class Forbidden(DomainError):
    status = 403


class Conflict(DomainError):
    """The request is valid but conflicts with the current state (already decided, not verified...)."""

    status = 409


class InvalidInput(DomainError):
    status = 422
