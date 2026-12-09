"""payments service: computes and authorizes charges."""

from __future__ import annotations

import logging
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..common.app_factory import create_app
from ..common.config import service_config
from .pricing import FX_RATES, compute_charge

log = logging.getLogger("shopapp")


class ChargeRequest(BaseModel):
    order_id: str
    customer_id: int = Field(ge=1)
    amount_usd_cents: int = Field(gt=0)
    currency: str = "USD"


def build_app(telemetry: bool | None = None):
    app = create_app("payments", telemetry=telemetry)
    cfg = service_config("payments")

    @app.post("/charge")
    async def charge(req: ChargeRequest) -> dict:
        if req.currency.upper() not in FX_RATES:
            raise HTTPException(status_code=422, detail=f"unsupported currency {req.currency}")
        result = compute_charge(req.amount_usd_cents, req.currency, req.customer_id, int(cfg["fee_bps"]))
        if result.total_cents > int(cfg["fraud_limit_cents"]) * FX_RATES[req.currency.upper()]:
            log.warning("charge declined by fraud limit", extra={"ctx": {"order_id": req.order_id}})
            raise HTTPException(status_code=402, detail="declined")
        auth_id = uuid.uuid4().hex[:12]
        log.info("charge authorized", extra={"ctx": {"order_id": req.order_id, "auth_id": auth_id}})
        return {"authorization_id": auth_id, **result.as_dict()}

    return app


app = build_app()
