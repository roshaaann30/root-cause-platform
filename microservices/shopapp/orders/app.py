"""orders service: prices the cart, reserves stock and charges the customer."""

from __future__ import annotations

import asyncio
import logging
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..common.app_factory import ServiceClient, create_app
from ..common.config import service_config, service_url

log = logging.getLogger("shopapp")


class OrderItem(BaseModel):
    sku: str
    qty: int = Field(gt=0, le=100)


class OrderRequest(BaseModel):
    customer_id: int = Field(ge=1)
    currency: str = "USD"
    items: list[OrderItem] = Field(min_length=1)


def build_app(telemetry: bool | None = None, transports: dict | None = None):
    app = create_app("orders", telemetry=telemetry)
    cfg = service_config("orders")
    transports = transports or {}

    def client(target: str, timeout: float) -> ServiceClient:
        return ServiceClient("orders", target, service_url(target), timeout, transports.get(target))

    catalog = client("catalog", cfg["timeout_s"])
    inventory = client("inventory", cfg["timeout_s"])
    payments = client("payments", cfg["payments_timeout_s"])

    @app.post("/orders")
    async def create_order(req: OrderRequest) -> dict:
        order_id = f"ord_{uuid.uuid4().hex[:10]}"
        products = await asyncio.gather(
            *(catalog.request("GET", f"/products/{item.sku}") for item in req.items)
        )
        for item, product in zip(req.items, products, strict=True):
            if product.get("_status") == 404:
                raise HTTPException(status_code=404, detail=f"unknown sku {item.sku}")
        amount = sum(p["price_cents"] * i.qty for p, i in zip(products, req.items, strict=True))

        reservation = await inventory.request(
            "POST", "/reserve", json={"order_id": order_id, "items": [i.model_dump() for i in req.items]}
        )
        if reservation.get("_status"):
            raise HTTPException(status_code=409, detail=reservation.get("detail", "reservation failed"))

        charge = await payments.request(
            "POST",
            "/charge",
            json={
                "order_id": order_id,
                "customer_id": req.customer_id,
                "amount_usd_cents": amount,
                "currency": req.currency,
            },
        )
        if charge.get("_status"):
            raise HTTPException(status_code=402, detail=charge.get("detail", "payment declined"))
        log.info("order placed", extra={"ctx": {"order_id": order_id, "total_cents": charge["total_cents"]}})
        return {"order_id": order_id, "status": "confirmed", "charge": charge}

    return app


app = build_app()
