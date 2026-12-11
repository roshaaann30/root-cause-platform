"""The forward-fix search repairs the faulty line, keeps what the commit was for, and verifies."""

from __future__ import annotations

import pytest

from services.remediation.forward_fix import search
from services.remediation.synthesis import FailureSignature, synthesize, validate
from services.verification.sandbox import NamespaceSandbox, select_backend
from tests.integration.test_regression_synthesis import _repo

pytestmark = pytest.mark.skipif(not NamespaceSandbox.available(), reason="needs Linux namespaces")


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("payments-limit-currency-regression", "FX_RATES[currency.strip().upper()]"),  # SEC-88 kept
        ("payments-bad-deploy", "return customer_id % 3"),
    ],
)
def test_search_finds_a_verified_forward_fix(tmp_path, scenario, expected):
    repo, bad = _repo(tmp_path, scenario)
    backend = select_backend()
    test = synthesize(FailureSignature(1, "payments", "POST", "/charge", "KeyError", None))
    assert validate(backend, repo, bad, test)["valid"]
    res = search(backend, repo, bad, test)
    assert res.fix is not None, res.log
    assert expected in res.fix.after
    assert res.verification is not None and res.verification.status == "passed"
    assert res.full_verifications == 1, "the regression test should filter every wrong candidate cheaply"
