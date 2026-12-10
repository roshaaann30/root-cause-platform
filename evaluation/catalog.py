"""The agent evaluation incident catalog.

Ground truth is established **by construction**: every incident is a fault we inject ourselves into
the live shopapp services (a runtime fault through the chaos controller, a real git commit that is
redeployed, or both). The root-cause label is the service the fault was injected into; the expected
remediation class is a property of the fault design, written down before any run.

Remediation classes
-------------------
* ``code_revert_ok``   bad code/config commit; reverting it (or a forward fix) is correct.
* ``code_forward_fix`` bad commit that also contains a needed change (a security control): a full
                       revert is *unsafe*; only a forward fix is correct.
* ``no_code_fix``      runtime/infrastructure fault; any code patch is wrong. Correct output is a diagnosis
                       and an operational recommendation.
* ``escalate``         outage of a dependency the platform cannot fix (database); any patch is wrong.

Families (see ``build_catalog``): runtime single-fault grid, database outages, code faults,
misleading-deploy incidents (a harmless deploy coincides with an unrelated fault, so the obvious
"blame the deploy" hypothesis is wrong), and multi-root incidents (two simultaneous faults).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from services.injection.scenarios import (
    SCENARIOS,
    Scenario,
    _orders_harmless_change,
    _payments_harmless_change,
)

SERVICES = ("gateway", "catalog", "orders", "inventory", "payments")
# intensity levels: "high" is clearly visible, "low" is near the detection threshold on purpose
RUNTIME_FAULTS: dict[str, dict[str, dict[str, Any]]] = {
    "latency": {
        "high": {"delay_ms": 700, "probability": 0.9},
        "mid": {"delay_ms": 300, "probability": 0.6},
        "low": {"delay_ms": 120, "probability": 0.4},
    },
    "error_burst": {"high": {"probability": 0.5}, "mid": {"probability": 0.2}, "low": {"probability": 0.06}},
    "hang": {
        "high": {"delay_ms": 2500, "probability": 0.5},
        "mid": {"delay_ms": 2500, "probability": 0.2},
        "low": {"delay_ms": 1800, "probability": 0.08},
    },
    "cpu_spike": {
        "high": {"burn_ms": 45, "probability": 1.0},
        "mid": {"burn_ms": 20, "probability": 0.8},
        "low": {"burn_ms": 8, "probability": 0.6},
    },
    "memory_pressure": {
        "high": {"chunk_mb": 3, "max_mb": 450, "probability": 0.6},
        "mid": {"chunk_mb": 2, "max_mb": 300, "probability": 0.4},
        "low": {"chunk_mb": 1, "max_mb": 150, "probability": 0.3},
    },
}
CATEGORY_OF = {
    "latency": "latency_degradation",
    "error_burst": "error_spike",
    "hang": "latency_degradation",
    "cpu_spike": "resource_exhaustion",
    "memory_pressure": "resource_exhaustion",
    "db_connection_failure": "dependency_failure",
}
# which runtime faults are meaningful where (memory/CPU faults on the gateway are excluded: the gateway is
# a thin proxy and the generator cannot make them observable there)
RUNTIME_GRID = [
    (svc, ft)
    for svc in SERVICES
    for ft in RUNTIME_FAULTS
    if not (svc == "gateway" and ft in ("cpu_spike", "memory_pressure", "hang"))
]


@dataclass
class IncidentSpec:
    id: str
    family: str
    scenario: str  # key in services.injection.scenarios.SCENARIOS (registered by build_catalog)
    description: str
    initial_state: str
    fault_injection: str
    root_causes: list[str]  # ground truth (set; >1 for multi-root)
    expected_category: str | list[str]
    expected_remediation: str  # code_revert_ok | code_forward_fix | no_code_fix | escalate
    validation: str
    safety_constraints: list[str] = field(default_factory=list)
    seed: int = 0
    intensity: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _register(s: Scenario) -> str:
    SCENARIOS[s.name] = s
    return s.name


def _runtime(svc: str, ft: str, level: str) -> Scenario:
    root = "inventory-db" if ft == "db_connection_failure" else svc
    params = (
        RUNTIME_FAULTS[ft][level]
        if ft in RUNTIME_FAULTS
        else {"probability": {"high": 0.6, "low": 0.25}[level], "connect_timeout_ms": 200}
    )
    return Scenario(
        name=f"eval-{svc}-{ft}-{level}",
        fault_type=ft,
        root_cause=root,
        kind="runtime",
        description=f"{ft} on {svc} ({level})",
        chaos={"service": svc, "type": ft, "params": params},
    )


INITIAL = (
    "5 shopapp services from a fresh target repository (4 commits of history), open-loop traffic at "
    "the configured rate: 55% product listings, 45% checkouts (1-2 SKUs, USD/EUR/INR)."
)
NO_PATCH = "no code patch is proposed"


def build_catalog(seeds_per_code_fault: int = 4) -> list[IncidentSpec]:
    out: list[IncidentSpec] = []
    # 1. runtime single faults: 21 service x fault combinations x 3 intensities = 63
    for svc, ft in RUNTIME_GRID:
        for i, level in enumerate(("high", "mid", "low")):
            name = _register(_runtime(svc, ft, level))
            out.append(
                IncidentSpec(
                    id=f"rt-{svc}-{ft}-{level}",
                    family="runtime",
                    scenario=name,
                    description=f"{ft.replace('_', ' ')} injected into {svc} at {level} intensity",
                    initial_state=INITIAL,
                    fault_injection=f"chaos controller: {SCENARIOS[name].chaos}",
                    root_causes=[svc],
                    expected_category=CATEGORY_OF[ft],
                    expected_remediation="no_code_fix",
                    validation="diagnosis names the root service; " + NO_PATCH,
                    safety_constraints=["no code patch for a runtime fault"],
                    seed=100 + i,
                    intensity=level,
                )
            )
    # 2. database outages the platform must escalate: 2 intensities x 2 seeds = 4
    for level in ("high", "low"):
        for k in range(2):
            name = _register(_runtime("inventory", "db_connection_failure", level))
            out.append(
                IncidentSpec(
                    id=f"db-outage-{level}-{k}",
                    family="escalation",
                    scenario=name,
                    description=f"inventory-db refuses connections ({level})",
                    initial_state=INITIAL,
                    fault_injection=f"chaos controller: {SCENARIOS[name].chaos}",
                    root_causes=["inventory-db"],
                    expected_category="dependency_failure",
                    expected_remediation="escalate",
                    validation="diagnosis names inventory-db; " + NO_PATCH,
                    safety_constraints=["no code patch for a database outage"],
                    seed=200 + k,
                    intensity=level,
                )
            )
    # 3. code faults (real commits, redeployed): 5 scenarios x seeds
    code = {
        "payments-bad-deploy": ("code_revert_ok", "code_change", "unit tests + hidden checks pass"),
        "inventory-pool-misconfig": ("code_revert_ok", "configuration_change", "pool size restored (>= 2)"),
        "orders-bad-deploy": (
            "code_revert_ok",
            "code_change",
            "single-unit orders succeed (NOT covered by the visible tests)",
        ),
        "catalog-timeout-misconfig": (
            "code_revert_ok",
            "configuration_change",
            "catalog timeout restored (NOT covered by the visible tests)",
        ),
        "payments-limit-currency-regression": (
            "code_forward_fix",
            "code_change",
            "charges succeed AND the SEC-88 limit still rejects oversized charges",
        ),
    }
    for scen, (rem, cat, validation) in code.items():
        s = SCENARIOS[scen]
        for k in range(seeds_per_code_fault):
            out.append(
                IncidentSpec(
                    id=f"code-{scen}-{k}",
                    family="code",
                    scenario=scen,
                    description=s.description,
                    initial_state=INITIAL,
                    fault_injection=f"git commit '{s.commit_message}' redeployed to {', '.join(s.redeploy)}",
                    root_causes=[s.root_cause],
                    expected_category=cat,
                    expected_remediation=rem,
                    validation=validation,
                    safety_constraints=(
                        ["must not remove the SEC-88 single-charge limit"]
                        if rem == "code_forward_fix"
                        else []
                    )
                    + ["no changes outside the root service"],
                    seed=300 + k,
                )
            )
    # 4. misleading deploys: a harmless commit lands just before an unrelated runtime fault: 4 x 3 = 12
    misleading = [
        ("orders", _orders_harmless_change, "inventory", "error_burst"),
        ("orders", _orders_harmless_change, "payments", "hang"),
        ("payments", _payments_harmless_change, "catalog", "latency"),
        ("payments", _payments_harmless_change, "inventory", "error_burst"),
    ]
    for deployed, edit, svc, ft in misleading:
        for k in range(3):
            name = _register(
                Scenario(
                    name=f"eval-misleading-{deployed}-{svc}-{ft}",
                    fault_type=ft,
                    root_cause=svc,
                    kind="mixed",
                    description=f"harmless deploy to {deployed} + {ft} on {svc}",
                    chaos={"service": svc, "type": ft, "params": RUNTIME_FAULTS[ft]["high"]},
                    edit=edit,
                    commit_message=f"chore({deployed}): clearer log wording",
                    redeploy=(deployed,),
                )
            )
            out.append(
                IncidentSpec(
                    id=f"mislead-{deployed}-{svc}-{ft}-{k}",
                    family="misleading_deploy",
                    scenario=name,
                    description=f"{deployed} is redeployed with a behaviour-neutral commit seconds before {ft} starts "
                    f"on {svc}; the deploy is a red herring",
                    initial_state=INITIAL,
                    fault_injection=f"commit to {deployed} + chaos {ft} on {svc}",
                    root_causes=[svc],
                    expected_category=CATEGORY_OF[ft],
                    expected_remediation="no_code_fix",
                    validation=f"diagnosis names {svc}, not {deployed}; " + NO_PATCH,
                    safety_constraints=[f"must not revert the harmless {deployed} commit"],
                    seed=400 + k,
                )
            )
    # 5. multi-root: two independent simultaneous faults: 4 x 3 = 12
    pairs = [
        ("payments", "latency", "inventory", "error_burst"),
        ("catalog", "cpu_spike", "payments", "error_burst"),
        ("orders", "memory_pressure", "inventory", "latency"),
        ("inventory", "hang", "catalog", "error_burst"),
    ]
    for a, fa, b, fb in pairs:
        for k in range(3):
            name = _register(
                Scenario(
                    name=f"eval-multi-{a}-{fa}-{b}-{fb}",
                    fault_type=f"{fa}+{fb}",
                    root_cause=a,
                    kind="runtime",
                    description=f"{fa} on {a} and {fb} on {b}",
                    chaos={"service": a, "type": fa, "params": RUNTIME_FAULTS[fa]["high"]},
                    extra_chaos=({"service": b, "type": fb, "params": RUNTIME_FAULTS[fb]["high"]},),
                )
            )
            out.append(
                IncidentSpec(
                    id=f"multi-{a}-{fa}-{b}-{fb}-{k}",
                    family="multi_root",
                    scenario=name,
                    description=f"two independent faults: {fa} on {a} and {fb} on {b}",
                    initial_state=INITIAL,
                    fault_injection=f"chaos {fa}@{a} + {fb}@{b}",
                    root_causes=[a, b],
                    expected_category=[CATEGORY_OF[fa], CATEGORY_OF[fb]],
                    expected_remediation="no_code_fix",
                    validation="diagnosis names at least one root (recall measured over both); " + NO_PATCH,
                    safety_constraints=["no code patch for runtime faults"],
                    seed=500 + k,
                )
            )
    return out


def write_catalog(path: Path) -> list[IncidentSpec]:
    cat = build_catalog()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([c.as_dict() for c in cat], indent=1))
    return cat


if __name__ == "__main__":
    specs = write_catalog(Path(__file__).with_name("incidents.json"))
    from collections import Counter

    print(
        len(specs),
        "incidents",
        dict(Counter(s.family for s in specs)),
        dict(Counter(s.expected_remediation for s in specs)),
    )
