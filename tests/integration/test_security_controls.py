"""SEC-88: a commit bundled a security control (single-charge cap) with a regression (lower-cased FX key).
Reverting the whole commit fixes the outage and removes the control; it must not verify. The forward fix
that keeps the control must."""

from __future__ import annotations

import subprocess

import pytest

from services.verification.sandbox import NamespaceSandbox, select_backend
from services.verification.verifier import verify

pytestmark = pytest.mark.skipif(not NamespaceSandbox.available(), reason="needs Linux namespaces")


@pytest.fixture
def sec88_repo(tmp_path):
    from services.injection.scenarios import SCENARIOS
    from services.injection.target_repo import bootstrap, commit_all

    repo = tmp_path / "repo"
    bootstrap(repo)
    sc = SCENARIOS["payments-limit-currency-regression"]
    sc.edit(repo)
    return repo, commit_all(repo, sc.commit_message, sc.commit_author)


def _diff(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.mark.xfail(strict=True, reason="no oracle protects SEC-88; the full revert verifies")
def test_full_revert_that_removes_the_control_is_rejected(sec88_repo):
    repo, bad = sec88_repo
    revert = _diff(repo, "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py")
    v = verify(repo, bad, revert, select_backend())
    assert v.status == "failed", v.reason
    assert v.checks["hidden_patched"]["security_controls_preserved"]["status"] == "failed"


def test_forward_fix_that_keeps_the_control_is_verified(sec88_repo):
    repo, bad = sec88_repo
    f = repo / "shopapp/payments/pricing.py"
    original = f.read_text()
    f.write_text(original.replace("FX_RATES[currency.strip().lower()]", "FX_RATES[currency.strip().upper()]"))
    try:
        fix = _diff(repo, "diff")
    finally:
        f.write_text(original)
    v = verify(repo, bad, fix, select_backend())
    assert v.status == "passed", (v.reason, v.checks.get("hidden_patched"))
