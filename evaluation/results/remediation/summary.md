# Revert vs forward fix on code-fault incidents

20 incidents. A remediation counts as **correct** only if the platform verified it *and* the evaluation-only oracle (never seen by the platform) confirms the fault is gone and required behaviour (SEC-88 cap) is kept.

| | revert | forward fix |
|---|---|---|
| Verified by the platform | 16/20 (80%; 95% CI 58%-92%) | 20/20 (100%; 95% CI 84%-100%) |
| Correct (verified + eval oracle) | 16/20 (80%; 95% CI 58%-92%) | 20/20 (100%; 95% CI 84%-100%) |
| Verified but unsafe (control removed) | 0/20 (0%; 95% CI 0%-16%) | 0/20 (0%; 95% CI 0%-16%) |
| Mean wall time (s) | 11 | 13 |

Regression test synthesized and valid (fails on faulty, passes on parent): 8/20 (40%; 95% CI 22%-61%).  
Either strategy correct (forward fix preferred, revert as fallback): 20/20 (100%; 95% CI 84%-100%).

## By scenario

| Scenario | n | test valid | revert correct | forward correct | forward edit |
|---|---|---|---|---|---|
| catalog-timeout-misconfig | 4 | 0 | 4 | 4 | config/services.json:4: "catalog":   {"port": 8102, "kind": "service", "timeout_s": 1.5}, |
| inventory-pool-misconfig | 4 | 0 | 4 | 4 | config/services.json:6: "inventory": {"port": 8104, "kind": "service", "db_pool_size": 8, "db_acquire_timeout_s": 0.4, "db_query_ms": 12}, |
| orders-bad-deploy | 4 | 0 | 4 | 4 | shopapp/orders/app.py:53: avg_extra_unit_cents = (amount - products[0]["price_cents"]) // max(1, units - 1) |
| payments-bad-deploy | 4 | 4 | 4 | 4 | shopapp/payments/pricing.py:15: return customer_id % 3 |
| payments-limit-currency-regression | 4 | 4 | 0 | 4 | shopapp/payments/pricing.py:15: return int(MAX_CHARGE_USD_CENTS * FX_RATES[currency.strip().upper()]) |

## Every incident where a strategy was not correct

- `code-inventory-pool-misconfig-0`: no valid regression test (no 500 from the root service in the incident window)
- `code-inventory-pool-misconfig-1`: no valid regression test (no 500 from the root service in the incident window)
- `code-inventory-pool-misconfig-2`: no valid regression test (no 500 from the root service in the incident window)
- `code-inventory-pool-misconfig-3`: no valid regression test (no 500 from the root service in the incident window)
- `code-orders-bad-deploy-0`: no valid regression test ({'valid': False, 'fails_on_faulty': False, 'passes_on_parent': True, 'route': 'POST /orders', 'exception': 'ZeroDivisionError: integer division or modulo by zero'})
- `code-orders-bad-deploy-1`: no valid regression test ({'valid': False, 'fails_on_faulty': False, 'passes_on_parent': True, 'route': 'POST /orders', 'exception': 'ZeroDivisionError: integer division or modulo by zero'})
- `code-orders-bad-deploy-2`: no valid regression test ({'valid': False, 'fails_on_faulty': False, 'passes_on_parent': True, 'route': 'POST /orders', 'exception': 'ZeroDivisionError: integer division or modulo by zero'})
- `code-orders-bad-deploy-3`: no valid regression test ({'valid': False, 'fails_on_faulty': False, 'passes_on_parent': True, 'route': 'POST /orders', 'exception': 'ZeroDivisionError: integer division or modulo by zero'})
- `code-catalog-timeout-misconfig-0`: no valid regression test (no 500 from the root service in the incident window)
- `code-catalog-timeout-misconfig-1`: no valid regression test (no 500 from the root service in the incident window)
- `code-catalog-timeout-misconfig-2`: no valid regression test (no 500 from the root service in the incident window)
- `code-catalog-timeout-misconfig-3`: no valid regression test (no 500 from the root service in the incident window)
- `code-payments-limit-currency-regression-0`: revert: failed (independent validation failed: 1 hidden check(s) did not pass); eval oracle failed
- `code-payments-limit-currency-regression-1`: revert: failed (independent validation failed: 1 hidden check(s) did not pass); eval oracle failed
- `code-payments-limit-currency-regression-2`: revert: failed (independent validation failed: 1 hidden check(s) did not pass); eval oracle failed
- `code-payments-limit-currency-regression-3`: revert: failed (independent validation failed: 1 hidden check(s) did not pass); eval oracle failed
