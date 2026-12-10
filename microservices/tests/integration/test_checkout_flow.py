"""Multi-service integration test: gateway -> orders -> {catalog, inventory, payments}.

Services are wired in-process through ASGI transports (no network), exercising real
request handling, serialization and error propagation across service boundaries.
"""

import logging

import httpx
import pytest
from shopapp.catalog.app import build_app as catalog_app
from shopapp.gateway.app import build_app as gateway_app
from shopapp.inventory.app import build_app as inventory_app
from shopapp.orders.app import build_app as orders_app
from shopapp.payments.app import build_app as payments_app


@pytest.fixture
def gateway(tmp_path):
    logging.getLogger("shopapp").setLevel(logging.INFO)  # exercise logging paths
    inventory = inventory_app(telemetry=False, db_path=str(tmp_path / "inv.db"))
    t = lambda app: httpx.ASGITransport(app=app)  # noqa: E731
    catalog = catalog_app(telemetry=False, transports={"inventory": t(inventory)})
    orders = orders_app(
        telemetry=False,
        transports={
            "catalog": t(catalog),
            "inventory": t(inventory),
            "payments": t(payments_app(telemetry=False)),
        },
    )
    gw = gateway_app(telemetry=False, transports={"catalog": t(catalog), "orders": t(orders)})
    return httpx.AsyncClient(transport=t(gw), base_url="http://gateway")


@pytest.mark.anyio
async def test_product_listing_includes_stock(gateway):
    resp = await gateway.get("/api/products")
    assert resp.status_code == 200
    products = resp.json()["products"]
    assert len(products) == 6 and all(p["in_stock"] > 0 for p in products)


@pytest.mark.anyio
@pytest.mark.parametrize("customer_id", [1, 2, 3, 4, 7, 8, 11, 12])
@pytest.mark.parametrize("currency", ["USD", "EUR", "INR"])
async def test_checkout_succeeds_for_all_customers(gateway, customer_id, currency):
    resp = await gateway.post(
        "/api/checkout",
        json={"customer_id": customer_id, "currency": currency, "items": [{"sku": "SKU-1002", "qty": 2}]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "confirmed"
    assert body["charge"]["currency"] == currency


@pytest.mark.anyio
async def test_unknown_sku_is_rejected(gateway):
    resp = await gateway.post("/api/checkout", json={"customer_id": 5, "items": [{"sku": "NOPE", "qty": 1}]})
    assert resp.status_code == 404


@pytest.fixture
def anyio_backend():
    return "asyncio"
