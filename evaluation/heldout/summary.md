| | result |
|---|---|
| Mutants evaluated | 20 (sampled from the eligible set; mutmut statuses: {'bad_survived': 148, 'ok_killed': 176, 'bad_timeout': 1}) |
| Incident detected | 9/20 (45%; 95% CI 26%-66%) |
| Regression test synthesized and valid | 2/20 (10%; 95% CI 3%-30%) |
| Full revert verified (exact restoration by construction) | 15/20 (75%; 95% CI 53%-89%) |
| Forward fix verified | 1/20 (5%; 95% CI 1%-24%) |
| Forward fix = exact restoration (counted correct) | 1/20 (5%; 95% CI 1%-24%) |
| ... on mutants a repair operator can invert (1) | 1/1 |
| ... on mutants no repair operator can invert (19) | 0/19 |

| mutant | file:line | type | invertible | detected | test valid | revert | forward fix |
|---|---|---|---|---|---|---|---|
| 11 | catalog/app.py:16 | string | no | yes | no | passed | none |
| 49 | catalog/app.py:37 | string | no | yes | no | passed | none |
| 54 | catalog/app.py:39 | string | no | yes | no | passed | none |
| 66 | catalog/app.py:48 | operator | no | no | no | not run | none |
| 79 | gateway/app.py:20 | string | no | no | no | not run | none |
| 103 | inventory/app.py:14 | statement_removed | no | yes | no | passed | none |
| 120 | inventory/app.py:41 | statement_removed | no | yes | no | passed | none |
| 123 | inventory/app.py:42 | statement_removed | no | yes | no | passed | none |
| 126 | inventory/app.py:44 | string | no | yes | no | passed | none |
| 128 | inventory/app.py:46 | multi_line | no | no | no | passed | none |
| 165 | inventory/db.py:57 | string | no | no | no | not run | none |
| 169 | inventory/db.py:60 | string | no | no | no | not run | none |
| 219 | orders/app.py:41 | multi_line | no | no | no | passed | none |
| 228 | orders/app.py:48 | operator | no | no | no | passed | none |
| 230 | orders/app.py:49 | number | yes | no | no | passed | exact |
| 249 | orders/app.py:64 | string | no | no | no | passed | none |
| 277 | payments/app.py:27 | statement_removed | no | yes | yes | passed | none |
| 300 | payments/app.py:39 | operator | no | no | no | not run | none |
| 309 | payments/pricing.py:7 | number | no | no | no | passed | none |
| 312 | payments/pricing.py:10 | multi_line | no | yes | yes | passed | none |
