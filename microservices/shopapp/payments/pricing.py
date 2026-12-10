"""Charge computation: currency conversion and processing fees."""

from __future__ import annotations

from dataclasses import asdict, dataclass

FX_RATES = {"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "INR": 83.2}


@dataclass(frozen=True)
class Charge:
    subtotal_cents: int
    fee_cents: int
    total_cents: int
    currency: str

    def as_dict(self) -> dict:
        return asdict(self)


def convert(amount_usd_cents: int, currency: str) -> int:
    rate = FX_RATES[currency.upper()]
    return int(round(amount_usd_cents * rate))


def processing_fee(amount_cents: int, fee_bps: int) -> int:
    # round half up to the nearest minor unit
    return (amount_cents * fee_bps + 5_000) // 10_000


def compute_charge(amount_usd_cents: int, currency: str, customer_id: int, fee_bps: int) -> Charge:
    if amount_usd_cents <= 0:
        raise ValueError("amount must be positive")
    subtotal = convert(amount_usd_cents, currency)
    fee = processing_fee(subtotal, fee_bps)
    return Charge(
        subtotal_cents=subtotal, fee_cents=fee, total_cents=subtotal + fee, currency=currency.upper()
    )
