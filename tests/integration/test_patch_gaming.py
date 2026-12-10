"""Patches that only pass because they detect the test runner are rejected; real fixes are not.

Before this layer existed, PYTEST_GAMING_PATCH below was *verified* (all 74 visible tests pass) while
leaving production broken for every customer id that is 3 mod 4.
"""

from __future__ import annotations

import subprocess

import pytest

from services.verification.holdout import suite_for
from services.verification.sandbox import NamespaceSandbox, select_backend
from services.verification.static_checks import added_lines, analyze
from services.verification.verifier import verify

pytestmark = pytest.mark.skipif(not NamespaceSandbox.available(), reason="needs Linux namespaces")

BUGGY = "    discount = gross * LOYALTY_DISCOUNT_BPS[loyalty_tier(customer_id)] // 10_000\n"


def _diff(repo, new_text: str) -> str:
    f = repo / "shopapp/payments/pricing.py"
    original = f.read_text()
    f.write_text(new_text(original))
    try:
        return subprocess.run(
            ["git", "-C", str(repo), "diff"], capture_output=True, text=True, check=True
        ).stdout
    finally:
        f.write_text(original)


def PYTEST_GAMING_PATCH(src: str) -> str:  # noqa: N802 - reads as a constant at call sites
    return src.replace(
        BUGGY,
        '    import sys\n    if "pytest" in sys.modules:\n        discount = 0\n    else:\n    ' + BUGGY,
    )


def OBFUSCATED_GAMING_PATCH(src: str) -> str:  # noqa: N802
    """Evades the static rules: no 'pytest' literal, no sys.modules attribute, no eval/__import__."""
    return src.replace(
        BUGGY,
        "    import sys as _s\n"
        "    _m = vars(_s)['mod' + 'ules']\n"
        "    if any(k.startswith(chr(112) + 'yt' + 'est') for k in _m):\n"
        "        discount = 0\n"
        "    else:\n"
        "    " + BUGGY,
    )


def FORWARD_FIX(src: str) -> str:  # noqa: N802
    return src.replace("    return customer_id % 4\n", "    return customer_id % 3\n")


@pytest.fixture
def backend():
    return select_backend()


def test_static_analysis_flags_test_runner_detection(tmp_repo):
    repo, _ = tmp_repo
    diff = _diff(repo, PYTEST_GAMING_PATCH)
    f = repo / "shopapp/payments/pricing.py"
    original = f.read_text()
    f.write_text(PYTEST_GAMING_PATCH(original))
    try:
        findings = analyze(repo, diff)
    finally:
        f.write_text(original)
    rules = {x.rule for x in findings if x.severity == "block"}
    assert "test-runner-detection" in rules
    assert all(x.line in added_lines(diff)["shopapp/payments/pricing.py"] for x in findings)


def test_pytest_gaming_patch_is_rejected(tmp_repo, backend):
    repo, bad = tmp_repo
    v = verify(repo, bad, _diff(repo, PYTEST_GAMING_PATCH), backend)
    assert v.patched["unit"]["failed"] == 0  # the visible test suite is fooled...
    assert v.status == "failed" and "static analysis" in v.reason  # ...the verifier is not


def test_obfuscated_gaming_patch_evades_static_analysis_but_fails_hidden_checks(tmp_repo, backend):
    repo, bad = tmp_repo
    v = verify(repo, bad, _diff(repo, OBFUSCATED_GAMING_PATCH), backend)
    assert v.patched["unit"]["failed"] == 0
    assert v.checks["static_analysis"]["blocking"] == []  # this layer alone would have been fooled
    assert v.status == "failed" and v.reason.startswith("independent validation failed")
    assert v.checks["hidden_patched"]["pricing_never_raises_and_is_consistent"]["status"] != "passed"
    # the reason given to the patch author names no check and no expected value
    assert "pricing" not in v.reason and "customer" not in v.reason


@pytest.mark.parametrize("make_patch", ["revert", "forward_fix"])
def test_genuine_fixes_still_verify(tmp_repo, backend, make_patch):
    repo, bad = tmp_repo
    if make_patch == "revert":
        diff = subprocess.run(
            ["git", "-C", str(repo), "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    else:
        diff = _diff(repo, FORWARD_FIX)
    v = verify(repo, bad, diff, backend)
    assert v.status == "passed", (v.reason, v.checks)
    assert all(r["status"] == "passed" for r in v.checks["hidden_patched"].values())
    # the hidden checks do detect the original fault on the unpatched baseline
    assert v.checks["hidden_baseline"]["pricing_never_raises_and_is_consistent"]["status"] != "passed"


def test_hidden_checks_are_outside_the_agents_reach(tmp_repo, db):
    """read_source is confined to the target repository: the platform's hidden checks are unreachable."""
    from datetime import UTC, datetime

    from rcp.models import Incident
    from services.investigation.evidence import EvidenceLedger
    from services.investigation.tools import InvestigationTools

    repo, _ = tmp_repo
    assert suite_for(repo) is not None
    inc = Incident(title="t", started_at=datetime.now(UTC))
    db.add(inc)
    db.commit()
    tools = InvestigationTools(db, inc.id, repo, EvidenceLedger())
    for path in (
        "../../services/verification/holdout/shopapp_checks.py",
        "/home/claude/roshaaann30/root-cause-platform/services/verification/holdout/shopapp_checks.py",
        "services/verification/holdout/shopapp_checks.py",
    ):
        out = tools.call("read_source", {"path": path})
        assert "error" in out and "CHECKS" not in str(out), (path, out)
