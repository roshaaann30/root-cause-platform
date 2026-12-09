"""inventory service: stock levels and reservations backed by inventory-db."""

from __future__ import annotations

import logging

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..common.app_factory import create_app
from ..common.config import service_config
from .db import InventoryDB

log = logging.getLogger("shopapp")


class ReserveItem(BaseModel):
    sku: str
    qty: int = Field(gt=0, le=100)


class ReserveRequest(BaseModel):
    order_id: str
    items: list[ReserveItem]


def build_app(telemetry: bool | None = None, db_path: str | None = None):
    app = create_app("inventory", telemetry=telemetry)
    cfg = service_config("inventory")
    db = InventoryDB(
        pool_size=int(cfg["db_pool_size"]),
        acquire_timeout_s=float(cfg["db_acquire_timeout_s"]),
        query_ms=float(cfg.get("db_query_ms", 10)),
        chaos=app.state.chaos,
        path=db_path,
    )
    app.state.db = db

    @app.get("/stock")
    async def stock(skus: str) -> dict:
        wanted = [s for s in skus.split(",") if s]
        placeholders = ",".join("?" for _ in wanted)
        rows = await db.execute(f"SELECT sku, qty FROM stock WHERE sku IN ({placeholders})", tuple(wanted))
        return {"levels": {sku: qty for sku, qty in rows}}

    @app.post("/reserve")
    async def reserve(req: ReserveRequest) -> dict:
        for item in req.items:
            rows = await db.execute("SELECT qty FROM stock WHERE sku = ?", (item.sku,))
            if not rows:
                raise HTTPException(status_code=404, detail=f"unknown sku {item.sku}")
            if rows[0][0] < item.qty:
                raise HTTPException(status_code=409, detail=f"insufficient stock for {item.sku}")
            await db.execute("UPDATE stock SET qty = qty - ? WHERE sku = ?", (item.qty, item.sku))
        log.info("reserved %d line items for order %s", len(req.items), req.order_id)
        return {"order_id": req.order_id, "reserved": True}

    return app


app = build_app()
