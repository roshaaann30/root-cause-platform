"""Configuration guard-rails (run in CI before every deploy)."""

from shopapp.common.config import load_config


def test_every_service_has_a_unique_port():
    ports = [svc["port"] for svc in load_config()["services"].values()]
    assert len(ports) == len(set(ports))


def test_inventory_pool_can_absorb_peak_concurrency():
    inv = load_config()["services"]["inventory"]
    # capacity planning: peak load needs >= 4 concurrent DB connections
    assert inv["db_pool_size"] >= 4
    assert inv["db_acquire_timeout_s"] >= 0.2


def test_dependency_timeouts_are_bounded():
    svc = load_config()["services"]
    assert 0.5 <= svc["orders"]["payments_timeout_s"] <= svc["gateway"]["timeout_s"]
