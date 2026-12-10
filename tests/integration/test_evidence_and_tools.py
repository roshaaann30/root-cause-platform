import ast
import inspect
from datetime import UTC, datetime, timedelta

import pytest

from rcp.models import Commit, FaultInjection, Incident, LogRecord, Service, Span
from services.investigation import tools as tools_module
from services.investigation.evidence import EvidenceLedger, validate_report
from services.investigation.schemas import RootCauseReport
from services.investigation.tools import InvestigationTools

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def seeded(db, tmp_repo):
    repo, bad = tmp_repo
    db.add_all([Service(name="payments", kind="service"), Service(name="orders", kind="service")])
    db.add(
        Span(
            span_id="1" * 16,
            trace_id="a" * 32,
            parent_span_id=None,
            service="payments",
            name="POST /charge",
            kind="SERVER",
            start_time=T0 + timedelta(seconds=5),
            end_time=T0 + timedelta(seconds=5),
            duration_ms=3.0,
            status_code="ERROR",
            http_status=500,
            attributes={"exception.type": "KeyError"},
        )
    )
    db.add(
        LogRecord(
            id=1,
            ts=T0 + timedelta(seconds=5),
            service="payments",
            level="ERROR",
            message="unhandled error processing POST /charge",
            trace_id="a" * 32,
            exception='Traceback\n  File "shopapp/payments/pricing.py", line 43, in compute_charge\nKeyError: 3',
        )
    )
    db.add(
        Commit(
            hash=bad,
            author="x",
            committed_at=T0,
            message="feat",
            files=["shopapp/payments/pricing.py"],
            services=["payments"],
            diff="...",
        )
    )
    label = FaultInjection(
        scenario="secret-scenario", fault_type="faulty_deployment", target_service="payments", started_at=T0
    )
    db.add(label)
    db.flush()
    inc = Incident(
        title="t",
        started_at=T0,
        affected_services=["payments", "orders"],
        injection_id=label.id,
        summary={"window_range": [T0.isoformat(), (T0 + timedelta(seconds=30)).isoformat()]},
    )
    db.add(inc)
    db.commit()
    return db, repo, bad, inc.id


def _report(inc_id, refs, **kw):
    base = dict(
        incident_id=inc_id,
        suspected_service="payments",
        fault_category="code_change",
        summary="s",
        evidence_chain=[{"ref": r, "observation": "o"} for r in refs],
        confidence=0.8,
        confidence_label="high",
        recommended_next_step="n",
        alternative_explanations=[{"service": "orders", "explanation": "e", "why_less_likely": "w"}],
    )
    base.update(kw)
    return RootCauseReport(**base)


def test_validator_accepts_only_ledger_backed_citations(seeded):
    db, repo, bad, inc_id = seeded
    ledger = EvidenceLedger()
    tools = InvestigationTools(db, inc_id, repo, ledger)
    logs = tools.search_logs(level="ERROR")
    assert logs["groups"][0]["frames"][-1]["line"] == 43
    tools.get_trace("a" * 32)
    tools.list_commits()
    good = _report(
        inc_id, ["log:1", f"trace:{'a' * 32}", f"commit:{bad}"], trace_ids=["a" * 32], commit_hashes=[bad]
    )
    assert validate_report(good, ledger, db, inc_id).ok

    fabricated = _report(inc_id, ["log:1", f"trace:{'b' * 32}", f"commit:{bad}"], trace_ids=["b" * 32])
    res = validate_report(fabricated, ledger, db, inc_id)
    assert (
        not res.ok
        and any("never returned" in e for e in res.errors)
        and any("does not exist" in e for e in res.errors)
    )

    wrong_service = _report(
        inc_id, ["log:1", f"trace:{'a' * 32}", f"commit:{bad}"], suspected_service="nonexistent"
    )
    assert not validate_report(wrong_service, ledger, db, inc_id).ok


def test_tools_never_expose_ground_truth(seeded):
    db, repo, _, inc_id = seeded
    tools = InvestigationTools(db, inc_id, repo, EvidenceLedger())
    blob = str(tools.get_incident_overview()) + str(tools.search_logs()) + str(tools.list_commits())
    assert "secret-scenario" not in blob and "injection" not in blob
    tree = ast.parse(inspect.getsource(tools_module))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
    }
    names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert "FaultInjection" not in names and "injection_id" not in names


def test_source_access_is_confined_to_repo(seeded):
    db, repo, _, inc_id = seeded
    tools = InvestigationTools(db, inc_id, repo, EvidenceLedger())
    assert "error" in tools.call("read_source", {"path": "../../etc/passwd"})
    assert "error" in tools.call("read_source", {"path": "/etc/passwd"})
    assert "error" in tools.call("read_source", {"path": ".git/config"})
    ok = tools.call("read_source", {"path": "shopapp/payments/pricing.py", "start": 40, "end": 45})
    assert "LOYALTY_DISCOUNT_BPS" in ok["content"] and ok["ref"].startswith("file:")
    assert "error" in tools.call("no_such_tool", {})
