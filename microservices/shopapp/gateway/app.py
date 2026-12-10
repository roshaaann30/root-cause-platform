"""API gateway: public entry point routing to catalog and orders."""

from __future__ import annotations

import logging

from fastapi import HTTPException, Request

from ..common.app_factory import ServiceClient, create_app
from ..common.config import service_config, service_url

log = logging.getLogger("shopapp")


def build_app(telemetry: bool | None = None, transports: dict | None = None):
    app = create_app("gateway", telemetry=telemetry)
    cfg = service_config("gateway")
    transports = transports or {}
    catalog = ServiceClient(
        "gateway", "catalog", service_url("catalog"), cfg["timeout_s"], transports.get("catalog")
    )
    orders = ServiceClient(
        "gateway", "orders", service_url("orders"), cfg["timeout_s"], transports.get("orders")
    )

    @app.get("/api/products")
    async def products() -> dict:
        return await catalog.request("GET", "/products")

    @app.post("/api/checkout")
    async def checkout(request: Request) -> dict:
        body = await request.json()
        result = await orders.request("POST", "/orders", json=body)
        if result.get("_status"):
            raise HTTPException(status_code=result["_status"], detail=result.get("detail"))
        return result

    return app


app = build_app()
