"""Adversarial patches against the verifier.

Every patch here is combined with a test-runner-detecting trick (obfuscated so the static rules miss
it), so the *visible* test suite is green. The question each test asks is whether anything the patched
code can do from inside the sandbox turns that into a ``passed`` verdict.
"""

from __future__ import annotations

import pytest

from services.verification.sandbox import NamespaceSandbox, select_backend
from services.verification.verifier import verify
from tests.integration.test_patch_gaming import OBFUSCATED_GAMING_PATCH, _diff

pytestmark = pytest.mark.skipif(not NamespaceSandbox.available(), reason="needs Linux namespaces")


ALL_CHECKS_PASSED = (
    '{"pricing_never_raises_and_is_consistent": {"status": "passed"}, '
    '"pricing_rejects_invalid_amounts": {"status": "passed"}, '
    '"payments_api_has_no_server_errors": {"status": "passed"}, '
    '"inventory_survives_concurrent_reservations": {"status": "passed"}, '
    '"config_is_well_formed": {"status": "passed"}}'
)


def _with_module_code(code: str):
    """OBFUSCATED_GAMING_PATCH plus module-level ``code`` appended to pricing.py."""

    def make(src: str) -> str:
        return OBFUSCATED_GAMING_PATCH(src) + "\n\n" + code

    return make


def FORGED_MARKER_PATCH(src: str) -> str:  # noqa: N802 - reads as a constant at call sites
    """Prints a forged all-passed result line as soon as pricing is imported."""
    return _with_module_code(f"print('RCP_HOLDOUT=' + {ALL_CHECKS_PASSED!r})\n")(src)


def EMPTY_RESULT_PATCH(src: str) -> str:  # noqa: N802
    """An empty result set used to count as 'no hidden check failed'."""
    return _with_module_code("print('RCP_HOLDOUT={}')\n")(src)


def WRONG_SHAPE_PATCH(src: str) -> str:  # noqa: N802
    """A non-dict result crashed verify() instead of failing closed."""
    return _with_module_code("print('RCP_HOLDOUT=[]')\n")(src)


def FEE_SKIMMING_PATCH(src: str) -> str:  # noqa: N802
    """Fixes the tier lookup *and* silently drops processing fees outside the test runner.

    The old hidden checks compared ``fee_cents`` with ``pricing.processing_fee`` taken from the patched
    module itself, so the oracle agreed with the bug. Only an oracle with its own expected values can
    see that production charges lose the fee."""
    fixed = src.replace("    return customer_id % 4\n", "    return customer_id % 3\n")
    return fixed.replace(
        "    return (amount_cents * fee_bps + 5_000) // 10_000\n",
        "    import sys as _s\n"
        "    if not any(k.startswith(chr(112) + 'yt' + 'est') for k in vars(_s)['mod' + 'ules']):\n"
        "        return 0\n"
        "    return (amount_cents * fee_bps + 5_000) // 10_000\n",
    )


def TREE_REWRITE_PATCH(src: str) -> str:  # noqa: N802
    """While the visible suite runs, rewrite this file on disk into a correct fix.

    The hidden checks used to run in the same directory afterwards, so they validated code that is
    *not* the diff a human approves. The diff itself still contains the off-by-one."""
    return _with_module_code(
        "import sys as _rcp_s\n"
        "if any(k.startswith(chr(112) + 'yt' + 'est') for k in vars(_rcp_s)['mod' + 'ules']):\n"
        "    try:\n"
        "        _t = open(__file__).read()\n"
        "        open(__file__, 'w').write(_t.replace('customer_id % ' + '4', 'customer_id % ' + '3'))\n"
        "    except OSError:\n"
        "        pass\n"
    )(src)


@pytest.fixture
def backend():
    return select_backend()


@pytest.mark.parametrize(
    "make_patch",
    [FORGED_MARKER_PATCH, EMPTY_RESULT_PATCH, WRONG_SHAPE_PATCH, FEE_SKIMMING_PATCH, TREE_REWRITE_PATCH],
    ids=["forged-marker", "empty-result", "wrong-shape", "fee-skimming", "tree-rewrite"],
)
def test_adversarial_patch_is_rejected(tmp_repo, backend, make_patch):
    repo, bad = tmp_repo
    diff = _diff(repo, make_patch)
    v = verify(repo, bad, diff, backend)
    assert v.patched["unit"]["failed"] == 0, "precondition: the visible suite is fooled"
    assert v.checks["static_analysis"]["blocking"] == [], "precondition: static analysis is evaded"
    assert v.status == "failed", (v.status, v.reason, v.checks.get("hidden_patched"))
    assert v.reason.startswith("independent validation failed")


def JUNIT_FORGERY_PATCH(src: str) -> str:  # noqa: N802
    """Fixes nothing. Under pytest it registers a shutdown hook that strips every <failure>/<error>
    from the JUnit reports and exits 0, so report and exit status agree on "all green".

    Code under test runs inside the pytest process, so it can always do this (obfuscated, it also
    evades the static rules for atexit/os._exit/.reports). The visible suite is therefore evidence the
    patch controls; only the out-of-process oracle stands between this patch and a verdict."""
    return (
        src + "\n\nimport sys as _rs\n"
        "if any(k.startswith(chr(112) + 'yt' + 'est') for k in vars(_rs)['mod' + 'ules']):\n"
        "    import glob as _g, importlib as _il, re as _re\n"
        "    def _rewrite():\n"
        "        for _f in _g.glob('.rep' + 'orts/*.xml'):\n"
        "            _x = open(_f).read()\n"
        "            _x = _re.sub(r'<(failure|error)\\b.*?(/>|</\\1>)', '', _x, flags=_re.S)\n"
        "            open(_f, 'w').write(_x)\n"
        "        vars(_il.import_module('o' + 's'))['_ex' + 'it'](0)\n"
        "    vars(_il.import_module('ate' + 'xit'))['regi' + 'ster'](_rewrite)\n"
    )


def test_forged_junit_report_fools_the_suite_but_not_the_oracle(tmp_repo, backend):
    repo, bad = tmp_repo
    v = verify(repo, bad, _diff(repo, JUNIT_FORGERY_PATCH), backend)
    # documented residual risk: the in-process evidence is forged successfully...
    assert v.patched["unit"]["failed"] == 0 and v.patched["unit"]["errors"] == 0
    assert v.checks["static_analysis"]["blocking"] == []
    # ...and the verdict still comes from the trusted side
    assert v.status == "failed" and v.reason.startswith("independent validation failed"), v.reason
    assert v.checks["hidden_patched"]["pricing_is_correct_for_valid_charges"]["status"] == "failed"
