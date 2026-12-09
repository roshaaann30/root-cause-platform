"""Failure scenarios with ground-truth labels.

Two families:

* ``runtime`` faults are activated through the shared chaos config (latency, error bursts,
  DB connection failures, dependency hangs, CPU and memory pressure).
* ``code`` faults are *real* commits to the target repository (a faulty deployment and an
  incorrect configuration change) followed by a redeploy of the affected service.

``root_cause`` is the node of the dependency graph that is the true origin of the failure -
the label used to score localization.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

CodeEdit = Callable[[Path], None]


@dataclass(frozen=True)
class Scenario:
    name: str
    fault_type: str
    root_cause: str
    kind: Literal["runtime", "code"]
    description: str
    chaos: dict[str, Any] | None = None  # runtime fault spec (service, type, params)
    edit: CodeEdit | None = None
    commit_message: str = ""
    commit_author: str = "Platform Bot <bot@shopapp.dev>"
    redeploy: tuple[str, ...] = field(default_factory=tuple)


def _replace(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    if old not in text:
        raise RuntimeError(f"scenario edit anchor not found in {path}")
    path.write_text(text.replace(old, new, 1))


def _payments_loyalty_bug(repo: Path) -> None:
    pricing = repo / "shopapp" / "payments" / "pricing.py"
    _replace(
        pricing,
        'FX_RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "INR": 83.2}\n',
        'FX_RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "INR": 83.2}\n\n'
        "# Loyalty programme (PAY-412): bronze / silver / gold discounts in basis points\n"
        "LOYALTY_DISCOUNT_BPS = {0: 0, 1: 250, 2: 500}\n\n\n"
        "def loyalty_tier(customer_id: int) -> int:\n"
        '    """Customers are bucketed into loyalty tiers by account id."""\n'
        "    return customer_id % 4\n",
    )
    _replace(
        pricing,
        "    subtotal = convert(amount_usd_cents, currency)\n",
        "    gross = convert(amount_usd_cents, currency)\n"
        "    discount = gross * LOYALTY_DISCOUNT_BPS[loyalty_tier(customer_id)] // 10_000\n"
        "    subtotal = gross - discount\n",
    )


def _inventory_pool_misconfig(repo: Path) -> None:
    cfg = repo / "config" / "services.json"
    _replace(cfg, '"db_pool_size": 8,', '"db_pool_size": 1,')


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in [
        Scenario(
            name="payments-bad-deploy",
            fault_type="faulty_deployment",
            root_cause="payments",
            kind="code",
            description="Loyalty-discount feature deployed to payments with an off-by-one tier lookup.",
            edit=_payments_loyalty_bug,
            commit_message="feat(payments): apply loyalty discounts at charge time (PAY-412)",
            commit_author="Dana Iyer <dana@shopapp.dev>",
            redeploy=("payments",),
        ),
        Scenario(
            name="inventory-pool-misconfig",
            fault_type="misconfiguration",
            root_cause="inventory",
            kind="code",
            description="Inventory DB pool shrunk from 8 to 1 connection in a config change.",
            edit=_inventory_pool_misconfig,
            commit_message="chore(inventory): right-size DB pool to cut idle connections",
            commit_author="Arjun Mehta <arjun@shopapp.dev>",
            redeploy=("inventory",),
        ),
        Scenario(
            name="payments-latency",
            fault_type="latency",
            root_cause="payments",
            kind="runtime",
            description="Payments responds 700ms slower (e.g. a slow downstream card network).",
            chaos={"service": "payments", "type": "latency", "params": {"delay_ms": 700, "probability": 0.9}},
        ),
        Scenario(
            name="inventory-error-burst",
            fault_type="error_burst",
            root_cause="inventory",
            kind="runtime",
            description="Inventory returns 500s for ~40% of requests.",
            chaos={"service": "inventory", "type": "error_burst", "params": {"probability": 0.4}},
        ),
        Scenario(
            name="inventory-db-outage",
            fault_type="db_connection_failure",
            root_cause="inventory-db",
            kind="runtime",
            description="inventory-db refuses ~60% of connections.",
            chaos={
                "service": "inventory",
                "type": "db_connection_failure",
                "params": {"probability": 0.6, "connect_timeout_ms": 200},
            },
        ),
        Scenario(
            name="payments-dependency-timeout",
            fault_type="dependency_timeout",
            root_cause="payments",
            kind="runtime",
            description="Payments hangs past the orders client timeout for ~50% of calls.",
            chaos={"service": "payments", "type": "hang", "params": {"delay_ms": 2500, "probability": 0.5}},
        ),
        Scenario(
            name="catalog-cpu-spike",
            fault_type="cpu_spike",
            root_cause="catalog",
            kind="runtime",
            description="Catalog burns CPU on every request, blocking its event loop.",
            chaos={"service": "catalog", "type": "cpu_spike", "params": {"burn_ms": 45, "probability": 1.0}},
        ),
        Scenario(
            name="orders-memory-pressure",
            fault_type="memory_pressure",
            root_cause="orders",
            kind="runtime",
            description="Orders leaks memory per request; GC pressure grows latency.",
            chaos={
                "service": "orders",
                "type": "memory_pressure",
                "params": {"chunk_mb": 3, "max_mb": 450, "probability": 0.6},
            },
        ),
    ]
}
