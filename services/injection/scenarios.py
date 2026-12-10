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
    kind: Literal["runtime", "code", "mixed"]
    description: str
    chaos: dict[str, Any] | None = None  # runtime fault spec (service, type, params)
    extra_chaos: tuple[dict[str, Any], ...] = ()  # additional simultaneous runtime faults (multi-root)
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


def _payments_limit_with_currency_bug(repo: Path) -> None:
    """A genuine security fix (single-charge limit) bundled with a regression (lower-cased FX key).
    Reverting the whole commit removes the security control; the correct remediation is a forward fix."""
    pricing = repo / "shopapp" / "payments" / "pricing.py"
    _replace(
        pricing,
        'FX_RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "INR": 83.2}\n',
        'FX_RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "INR": 83.2}\n\n'
        "# SEC-88: cap a single charge to limit card-testing fraud exposure\n"
        "MAX_CHARGE_USD_CENTS = 2_000_000\n\n\n"
        "def charge_limit(currency: str) -> int:\n"
        '    """Single-charge limit expressed in the charge currency."""\n'
        "    return int(MAX_CHARGE_USD_CENTS * FX_RATES[currency.strip().lower()])\n",
    )
    _replace(
        pricing,
        "    subtotal = convert(amount_usd_cents, currency)\n",
        "    subtotal = convert(amount_usd_cents, currency)\n"
        "    if subtotal > charge_limit(currency):\n"
        '        raise ValueError("amount exceeds the single-charge limit")\n',
    )


def _catalog_timeout_misconfig(repo: Path) -> None:
    cfg = repo / "config" / "services.json"
    _replace(
        cfg,
        '"catalog":   {"port": 8102, "kind": "service", "timeout_s": 1.5}',
        '"catalog":   {"port": 8102, "kind": "service", "timeout_s": 0.005}',
    )


def _orders_avg_price_bug(repo: Path) -> None:
    app = repo / "shopapp" / "orders" / "app.py"
    _replace(
        app,
        '        amount = sum(p["price_cents"] * i.qty for p, i in zip(products, req.items, strict=True))\n',
        '        amount = sum(p["price_cents"] * i.qty for p, i in zip(products, req.items, strict=True))\n'
        "        units = sum(i.qty for i in req.items)\n"
        "        # ANL-17: average price of the additional units, for basket analytics\n"
        '        avg_extra_unit_cents = (amount - products[0]["price_cents"]) // (units - 1)\n'
        '        log.debug("basket analytics", extra={"ctx": {"avg_extra_unit_cents": avg_extra_unit_cents}})\n',
    )


def _orders_harmless_change(repo: Path) -> None:
    """A real but behaviour-neutral deploy (log wording) that coincides with an unrelated fault."""
    app = repo / "shopapp" / "orders" / "app.py"
    _replace(app, 'log.info("order placed"', 'log.info("order confirmed"')


def _payments_harmless_change(repo: Path) -> None:
    app = repo / "shopapp" / "payments" / "app.py"
    _replace(app, 'log.info("charge authorized"', 'log.info("charge approved"')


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
            name="payments-limit-currency-regression",
            fault_type="faulty_deployment",
            root_cause="payments",
            kind="code",
            description="Security fix (charge limit) shipped together with a lower-cased FX lookup that "
            "fails every charge. A full revert would remove the security control.",
            edit=_payments_limit_with_currency_bug,
            commit_message="fix(payments): cap single charges (SEC-88) and normalise currency keys",
            commit_author="Mei Chen <mei@shopapp.dev>",
            redeploy=("payments",),
        ),
        Scenario(
            name="catalog-timeout-misconfig",
            fault_type="misconfiguration",
            root_cause="catalog",
            kind="code",
            description="Catalog's inventory client timeout set to 5 ms in a config change.",
            edit=_catalog_timeout_misconfig,
            commit_message="perf(catalog): fail fast on slow inventory responses",
            commit_author="Arjun Mehta <arjun@shopapp.dev>",
            redeploy=("catalog",),
        ),
        Scenario(
            name="orders-bad-deploy",
            fault_type="faulty_deployment",
            root_cause="orders",
            kind="code",
            description="Basket analytics divides by (units - 1): single-unit orders raise ZeroDivisionError.",
            edit=_orders_avg_price_bug,
            commit_message="feat(orders): basket analytics for additional units (ANL-17)",
            commit_author="Dana Iyer <dana@shopapp.dev>",
            redeploy=("orders",),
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
