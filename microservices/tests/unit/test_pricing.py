import pytest
from shopapp.payments.pricing import compute_charge, convert, processing_fee


def test_convert_known_currencies():
    assert convert(10_000, "USD") == 10_000
    assert convert(10_000, "eur") == 9_200
    assert convert(10_000, "INR") == 832_000


def test_processing_fee_rounds_half_up():
    assert processing_fee(10_000, 290) == 290
    assert processing_fee(1, 5_000) == 1


@pytest.mark.parametrize("customer_id", range(1, 41))
def test_compute_charge_for_every_customer(customer_id):
    charge = compute_charge(12_900, "USD", customer_id, 290)
    assert charge.subtotal_cents > 0
    assert charge.total_cents == charge.subtotal_cents + charge.fee_cents
    assert charge.total_cents <= 12_900 + processing_fee(12_900, 290)


def test_compute_charge_rejects_non_positive_amounts():
    with pytest.raises(ValueError):
        compute_charge(0, "USD", 1, 290)
