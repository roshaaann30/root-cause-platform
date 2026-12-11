"""HTTP status codes come from the exception *type*, never from its message text."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.xfail(strict=True, reason="status codes derived from exception message text")


@pytest.fixture
def app_with_probe():
    from rcp import errors
    from services.api.main import app

    @app.get("/api/__error_probe/{kind}", include_in_schema=False)
    def probe(kind: str):
        raise {
            "conflict": errors.Conflict("upstream record not found while merging"),  # text says not found
            "notfound": errors.NotFound("patch 7"),
            "forbidden": errors.Forbidden("reviewers only"),
            "invalid": errors.InvalidInput("bad diff"),
        }[kind]

    yield app
    app.router.routes[:] = [
        r for r in app.router.routes if getattr(r, "path", "") != "/api/__error_probe/{kind}"
    ]


@pytest.mark.parametrize(
    "kind,status", [("conflict", 409), ("notfound", 404), ("forbidden", 403), ("invalid", 422)]
)
def test_domain_errors_map_by_type(app_with_probe, kind, status):
    r = TestClient(app_with_probe).get(f"/api/__error_probe/{kind}")
    assert r.status_code == status
    assert r.json()["detail"]


def test_approval_errors_are_typed():
    from rcp import errors
    from services.verification import approval

    assert issubclass(approval.ApprovalForbidden, errors.Forbidden)
    assert issubclass(approval.PatchNotFound, errors.NotFound)
    assert issubclass(approval.ApprovalConflict, errors.Conflict)
