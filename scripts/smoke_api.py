"""End-to-end smoke test over the HTTP API of a running deployment.

Assumes telemetry for a code-fault scenario has already been injected and ingested (see
``scripts/smoke_compose.sh``, which does that inside the worker container). Then, through the API only:

    login (reviewer) -> incident detected -> investigate -> patch verified in the sandbox
    -> approve -> staging branch created by the promotion job

Exit status 0 on success; on failure, prints the step that failed and exits 1.

    python scripts/smoke_api.py --base http://localhost:8000 --user smoke-reviewer --password-env SMOKE_PW
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

import httpx


class SmokeFailed(Exception):
    pass


def step(name: str) -> None:
    print(f"[smoke] {name}", flush=True)


def poll(fn, what: str, timeout_s: float, every_s: float = 2.0) -> Any:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        out = fn()
        if out:
            return out
        time.sleep(every_s)
    raise SmokeFailed(f"timed out after {timeout_s:.0f}s waiting for {what}")


def run(base: str, user: str, password: str, timeout_s: float) -> None:
    c = httpx.Client(base_url=base, timeout=30)

    step("health")
    h = c.get("/api/health")
    if h.status_code != 200 or h.json().get("status") != "ok":
        raise SmokeFailed(f"health: {h.status_code} {h.text[:200]}")

    step("login")
    r = c.post("/api/auth/login", json={"username": user, "password": password, "mode": "token"})
    if r.status_code != 200:
        raise SmokeFailed(f"login: {r.status_code} {r.text[:200]}")
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"

    step("incident detected")
    incidents = c.get("/api/incidents").json()
    labelled = [i for i in incidents if c.get(f"/api/incidents/{i['id']}").json().get("evaluation_label")]
    if not labelled:
        raise SmokeFailed(f"no incident matches the injected fault ({len(incidents)} incidents)")
    inc = labelled[0]

    step(f"investigate incident {inc['id']}")
    r = c.post(f"/api/incidents/{inc['id']}/investigate")
    if r.status_code != 202:
        raise SmokeFailed(f"investigate: {r.status_code} {r.text[:200]}")
    inv_id = r.json()["investigation_id"]

    def finished() -> dict[str, Any] | None:
        inv = c.get(f"/api/investigations/{inv_id}").json()
        return inv if inv["status"] in ("completed", "failed") else None

    inv = poll(finished, "the investigation", timeout_s)
    if inv["status"] != "completed":
        raise SmokeFailed(f"investigation {inv_id} {inv['status']}: {inv.get('error')}")

    step("patch verified in the sandbox")
    verified = [p for p in inv["patches"] if p["status"] == "verified"]
    if not verified:
        # say why, so a CI failure can be diagnosed from the log alone
        for st in inv.get("steps", []):
            print(f"  step {st['seq']} [{st['kind']}] {st['title']}", file=sys.stderr)
        for p in inv["patches"]:
            for v in p.get("verifications", []):
                print(
                    f"  patch {p['id']}: {v['status']} ({v.get('sandbox')}): {v.get('verdict_reason')}",
                    file=sys.stderr,
                )
                print("    " + (v.get("log") or "")[-1500:].replace("\n", "\n    "), file=sys.stderr)
        raise SmokeFailed(f"no verified patch; statuses: {[p['status'] for p in inv['patches']]}")
    patch_id = verified[0]["id"]

    step(f"approve patch {patch_id}")
    r = c.post(f"/api/patches/{patch_id}/approve", json={"comment": "smoke test"})
    if r.status_code != 200 or r.json()["status"] != "approved":
        raise SmokeFailed(f"approve: {r.status_code} {r.text[:200]}")

    step("staging branch created by the promotion job")
    branch = poll(
        lambda: c.get(f"/api/patches/{patch_id}").json().get("staging_branch"), "the staging branch", 120
    )
    if not str(branch).startswith("staging/"):
        raise SmokeFailed(f"unexpected branch {branch!r}")
    step(f"ok: {branch}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--user", required=True)
    ap.add_argument("--password-env", required=True, help="name of the env var holding the password")
    ap.add_argument("--timeout", type=float, default=600, help="seconds to wait for the investigation")
    a = ap.parse_args()
    try:
        run(a.base, a.user, os.environ[a.password_env], a.timeout)
    except SmokeFailed as exc:
        print(f"[smoke] FAILED: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
