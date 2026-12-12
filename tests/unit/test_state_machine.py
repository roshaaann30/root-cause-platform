"""The investigation workflow runner: nodes return partial state updates, routers pick the next node."""

import pytest

from services.investigation.workflow import END, RecursionLimit, Workflow


def _counter():
    wf = Workflow()
    wf.add_node("start", lambda s: {"n": 0, "log": ["start"]})
    wf.add_node("inc", lambda s: {"n": s["n"] + 1, "log": s["log"] + ["inc"]})
    wf.add_node("done", lambda s: {"log": s["log"] + ["done"]})
    wf.set_entry_point("start")
    wf.add_edge("start", "inc")
    wf.add_conditional_edges("inc", lambda s: "done" if s["n"] >= 3 else "inc", ["inc", "done"])
    wf.add_edge("done", END)
    return wf.compile()


def test_updates_are_merged_and_routes_followed():
    out = _counter().invoke({}, {"recursion_limit": 20})
    assert out["n"] == 3
    assert out["log"] == ["start", "inc", "inc", "inc", "done"]


def test_a_node_returning_none_changes_nothing():
    wf = Workflow()
    wf.add_node("a", lambda s: None)
    wf.set_entry_point("a")
    wf.add_edge("a", END)
    assert wf.compile().invoke({"x": 1}) == {"x": 1}


def test_recursion_limit_stops_a_loop():
    wf = Workflow()
    wf.add_node("a", lambda s: {})
    wf.set_entry_point("a")
    wf.add_edge("a", "a")
    with pytest.raises(RecursionLimit):
        wf.compile().invoke({}, {"recursion_limit": 5})


def test_a_router_may_only_return_declared_targets():
    wf = Workflow()
    wf.add_node("a", lambda s: {})
    wf.add_node("b", lambda s: {})
    wf.set_entry_point("a")
    wf.add_conditional_edges("a", lambda s: "nowhere", ["b"])
    with pytest.raises(ValueError):
        wf.compile().invoke({})


def test_wiring_errors_are_caught_at_compile_time():
    wf = Workflow()
    wf.add_node("a", lambda s: {})
    wf.set_entry_point("a")
    wf.add_edge("a", "missing")
    with pytest.raises(ValueError):
        wf.compile()
