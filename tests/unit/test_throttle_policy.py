from datetime import timedelta

from rcp.throttle import IP_POLICY, USER_POLICY, Policy


def test_delay_is_free_then_doubles_then_caps():
    p = Policy(free=3, cap=timedelta(seconds=10))
    assert [p.delay(n).total_seconds() for n in range(1, 9)] == [0, 0, 0, 1, 2, 4, 8, 10]


def test_username_delay_is_bounded_so_users_cannot_be_locked_out():
    assert USER_POLICY.delay(10_000) <= timedelta(seconds=60)
    assert IP_POLICY.delay(10_000) == timedelta(minutes=15)
