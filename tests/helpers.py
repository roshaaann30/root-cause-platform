"""Side-effect-free helpers shared by tests (conftest.py must not be imported twice)."""

from __future__ import annotations

import os

USING_POSTGRES = bool(os.environ.get("RCP_TEST_DATABASE_URL"))


def bearer(client, creds) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": creds[0], "password": creds[1], "mode": "token"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}
