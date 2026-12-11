"""A synthesized regression test is kept only if it fails on the faulty commit and passes on its parent."""

from __future__ import annotations

import ast

import pytest

from services.remediation.synthesis import FailureSignature, synthesize, validate
from services.verification.sandbox import NamespaceSandbox, select_backend

pytestmark = pytest.mark.skipif(not NamespaceSandbox.available(), reason="needs Linux namespaces")


def _repo(tmp_path, scenario):
    from services.injection.scenarios import SCENARIOS
    from services.injection.target_repo import bootstrap, commit_all

    repo = tmp_path / "repo"
    bootstrap(repo)
    sc = SCENARIOS[scenario]
    sc.edit(repo)
    return repo, commit_all(repo, sc.commit_message, sc.commit_author)


@pytest.mark.parametrize("scenario", ["payments-bad-deploy", "payments-limit-currency-regression"])
def test_charge_route_replay_reproduces_the_fault(tmp_path, scenario):
    repo, bad = _repo(tmp_path, scenario)
    sig = FailureSignature(1, "payments", "POST", "/charge", "KeyError: 3", "shopapp/payments/pricing.py:43")
    test = synthesize(sig)
    ast.parse(test.source)
    result = validate(select_backend(), repo, bad, test)
    assert result["valid"], result


def test_a_test_that_also_fails_on_the_parent_is_discarded(tmp_path):
    repo, bad = _repo(tmp_path, "payments-bad-deploy")
    sig = FailureSignature(1, "payments", "POST", "/no-such-route", "KeyError", None)
    result = validate(select_backend(), repo, bad, synthesize(sig))
    assert not result["valid"] and not result["passes_on_parent"]
