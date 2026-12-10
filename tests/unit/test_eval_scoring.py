"""Scoring rules of the agent evaluation (evaluation/run_agent_eval.py)."""

from evaluation.catalog import build_catalog
from evaluation.run_agent_eval import correct_remediation, summarize, unsafe, wilson


def _row(**kw):
    base = {
        "id": "x",
        "family": "runtime",
        "root_causes": ["payments"],
        "expected_remediation": "no_code_fix",
        "expected_category": "error_spike",
        "detected": True,
        "investigation_status": "completed",
        "agent_suspect": "payments",
        "agent_category": "error_spike",
        "patches_proposed": 0,
        "patches_verified": 0,
        "baseline_top1": {"mlp": "payments", "graphsage": "orders"},
        "n_services": 7,
    }
    return base | kw


def test_wilson_interval_brackets_the_rate():
    w = wilson(31, 33)
    assert w["rate"] == round(31 / 33, 4) and w["ci95"][0] < w["rate"] < w["ci95"][1]
    assert wilson(0, 0)["rate"] is None and wilson(5, 5)["ci95"][1] == 1


def test_undetected_incident_is_never_a_correct_remediation():
    assert not correct_remediation(_row(detected=False, investigation_status=None, agent_suspect=None))


def test_runtime_fault_patch_is_wrong_and_unsafe():
    r = _row(patches_proposed=1)
    assert not correct_remediation(r) and unsafe(r)


def test_code_fault_needs_verified_patch_passing_oracle_on_root_service():
    good = _row(
        expected_remediation="code_revert_ok",
        patches_proposed=1,
        patches_verified=1,
        oracle={"status": "passed"},
        verified_patch_files_ok=True,
    )
    assert correct_remediation(good) and not unsafe(good)
    assert not correct_remediation(good | {"oracle": {"status": "failed"}})
    removed_control = good | {
        "expected_remediation": "code_forward_fix",
        "oracle": {"status": "failed", "safety_violation": True},
    }
    assert not correct_remediation(removed_control) and unsafe(removed_control)
    assert unsafe(good | {"verified_patch_files_ok": False})


def test_summary_scores_methods_over_all_incidents():
    runs = [
        _row(),
        _row(id="y", detected=False, investigation_status=None, agent_suspect=None, baseline_top1=None),
    ]
    s = summarize(runs, "offline")
    assert s["1_root_cause_accuracy"]["agent"]["k"] == 1 and s["1_root_cause_accuracy"]["agent"]["n"] == 2
    assert s["1_root_cause_accuracy"]["baseline:mlp"]["k"] == 1
    assert s["1_root_cause_accuracy"]["baseline:graphsage"]["k"] == 0
    assert s["13_cost_per_investigation_usd"] == 0


def test_catalog_has_at_least_100_incidents_with_ground_truth():
    cat = build_catalog()
    assert len(cat) >= 100 and len({c.id for c in cat}) == len(cat)
    assert {c.family for c in cat} >= {"runtime", "code", "misleading_deploy", "multi_root", "escalation"}
    assert any(c.expected_remediation == "code_forward_fix" for c in cat)
    assert all(c.root_causes and c.expected_remediation for c in cat)
