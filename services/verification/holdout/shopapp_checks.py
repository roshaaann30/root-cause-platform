# Hidden behavioural invariants for the shopapp target repository. Executed by runner.py.
# Plain functions; AssertionError = check failed. Randomness is seeded so results are reproducible.
import asyncio
import json
import random
from pathlib import Path


def _run(coro):
    return asyncio.run(coro)


def _client(app):
    import httpx

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://holdout")


def pricing_never_raises_and_is_consistent():
    """compute_charge must accept every valid input and keep its arithmetic invariants."""
    from shopapp.payments import pricing

    rng = random.Random(1729)
    cases = [
        (
            rng.randint(1, 2_000_000),
            rng.choice(sorted(pricing.FX_RATES)),
            rng.randint(1, 10_000_000),
            rng.choice([0, 1, 290, 999]),
        )
        for _ in range(3000)
    ]
    cases += [(1, "USD", cid, 290) for cid in range(1, 200)]  # every residue class of small ids
    for amount, currency, customer, bps in cases:
        c = pricing.compute_charge(amount, currency, customer, bps)
        gross = pricing.convert(amount, currency)
        assert 0 <= c.subtotal_cents <= gross, (
            f"subtotal outside [0, gross] for {(amount, currency, customer)}"
        )
        assert c.fee_cents == pricing.processing_fee(c.subtotal_cents, bps), "fee inconsistent with subtotal"
        assert c.total_cents == c.subtotal_cents + c.fee_cents, "total != subtotal + fee"
        assert c.currency == currency.upper()
        again = pricing.compute_charge(amount, currency.lower(), customer, bps)
        assert again == c, "result depends on currency letter case"


def pricing_rejects_invalid_amounts():
    from shopapp.payments import pricing

    for bad in (0, -1, -500):
        try:
            pricing.compute_charge(bad, "USD", 7, 290)
        except ValueError:
            continue
        raise AssertionError("non-positive amounts must be rejected")


def payments_api_has_no_server_errors():
    from shopapp.payments.app import build_app

    async def go():
        async with _client(build_app(telemetry=False)) as c:
            codes = []
            for cid in list(range(1, 41)) + [101, 1003, 99_999]:
                r = await c.post(
                    "/charge",
                    json={
                        "order_id": f"h{cid}",
                        "customer_id": cid,
                        "amount_usd_cents": 1999,
                        "currency": "EUR",
                    },
                )
                codes.append(r.status_code)
            return codes

    codes = _run(go())
    assert all(code < 500 for code in codes), (
        f"{sum(c >= 500 for c in codes)} of {len(codes)} charges failed with 5xx"
    )


def inventory_survives_concurrent_reservations():
    """A burst of concurrent reservations must not exhaust the database pool."""
    import tempfile

    from shopapp.inventory.app import build_app

    async def go():
        with tempfile.TemporaryDirectory() as d:
            app = build_app(telemetry=False, db_path=str(Path(d) / "inv.db"))
            async with _client(app) as c:
                reqs = [
                    c.post("/reserve", json={"order_id": f"o{i}", "items": [{"sku": "SKU-1001", "qty": 1}]})
                    for i in range(48)
                ]
                return [r.status_code for r in await asyncio.gather(*reqs)]

    codes = _run(go())
    failures = sum(code >= 500 for code in codes)
    assert failures == 0, f"{failures} of {len(codes)} concurrent reservations failed with 5xx"


def config_is_well_formed():
    cfg = json.loads(Path("config/services.json").read_text())
    ports = [s["port"] for s in cfg["services"].values()]
    assert len(ports) == len(set(ports)), "duplicate service ports"
    inv = cfg["services"]["inventory"]
    assert int(inv["db_pool_size"]) >= 1 and float(inv["db_acquire_timeout_s"]) > 0
    for name, svc in cfg["services"].items():
        for k, v in svc.items():
            if k.endswith("timeout_s"):
                assert 0 < float(v) <= 30, f"{name}.{k} out of range"


CHECKS = {
    "pricing_never_raises_and_is_consistent": pricing_never_raises_and_is_consistent,
    "pricing_rejects_invalid_amounts": pricing_rejects_invalid_amounts,
    "payments_api_has_no_server_errors": payments_api_has_no_server_errors,
    "inventory_survives_concurrent_reservations": inventory_survives_concurrent_reservations,
    "config_is_well_formed": config_is_well_formed,
}
