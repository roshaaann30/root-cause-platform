"""catalog service: product listing enriched with live stock levels from inventory."""

from __future__ import annotations

import logging

from fastapi import HTTPException

from ..common.app_factory import ServiceClient, create_app
from ..common.config import service_config, service_url

log = logging.getLogger("shopapp")

PRODUCTS: dict[str, dict] = {
    "SKU-1001": {"name": "Mechanical keyboard", "price_cents": 8900},
    "SKU-1002": {"name": "USB-C dock", "price_cents": 12900},
    "SKU-1003": {"name": "27in monitor", "price_cents": 31900},
    "SKU-1004": {"name": "Noise-cancelling headphones", "price_cents": 24900},
    "SKU-1005": {"name": "Webcam 4K", "price_cents": 9900},
    "SKU-1006": {"name": "Laptop stand", "price_cents": 4900},
}


def build_app(telemetry: bool | None = None, transports: dict | None = None):
    app = create_app("catalog", telemetry=telemetry)
    transports = transports or {}
    inventory = ServiceClient(
        "catalog",
        "inventory",
        service_url("inventory"),
        service_config("catalog")["timeout_s"],
        transport=transports.get("inventory"),
    )

    @app.get("/products")
    async def list_products() -> dict:
        stock = await inventory.request("GET", "/stock", params={"skus": ",".join(PRODUCTS)})
        items = [
            {"sku": sku, **info, "in_stock": stock["levels"].get(sku, 0)} for sku, info in PRODUCTS.items()
        ]
        log.info("listed %d products", len(items))
        return {"products": items}

    @app.get("/products/{sku}")
    async def get_product(sku: str) -> dict:
        if sku not in PRODUCTS:
            raise HTTPException(status_code=404, detail=f"unknown sku {sku}")
        return {"sku": sku, **PRODUCTS[sku]}

    return app


app = build_app()
