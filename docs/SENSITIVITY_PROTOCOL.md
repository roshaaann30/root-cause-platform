# Pre-registered: does the RCAEval metric mapping explain the simulator-to-public gap?

**Observed (RE2-OB, 90 cases):** the MLP drops from 97 % top-1 on the simulator to 36 %, and to 0.07-0.20 on
network faults (delay, loss, socket), while it matches the heuristics on resource faults (disk, mem).

**Hypothesis H1:** part of the gap is caused by how RCAEval's metrics are mapped onto the platform's features,
not by the model: RCAEval has no p95/p99 (p90 stands in) and its `_error` unit is undocumented.

## Variants (fixed before running; `ml/external/rcaeval.py::VARIANTS`)

| variant | change from the baseline mapping | tests |
|---|---|---|
| `baseline` | as published | reference |
| `p50_tails` | p95/p99 from p50 instead of p90 | does the tail-latency proxy matter? |
| `error_as_fraction` | `_error` read as a fraction of requests (x workload) | is the error unit wrong? |
| `no_errors` | no error signal at all | how much do errors carry? |
| `no_graph` | no call-graph edges | how much does the topology carry? |

## Decision rule (fixed before running)

Same cases and same trained models in every variant, so every difference is caused by the mapping, not by
sampling. **H1 is supported** if any variant raises the MLP's AC@1 on network faults by **0.20 or more** over the
baseline mapping. Otherwise it is **not supported**, and the gap is attributed to distribution shift between
simulated and real fault signatures. All variants are reported whatever the outcome; the published headline
numbers stay those of the `baseline` mapping (choosing the best variant after the fact would be tuning on the test
set).

## How to run

```bash
python -m evaluation.rcaeval_sensitivity --cases data/rcaeval --out evaluation/results/rcaeval-sensitivity
```

Use the same `data/rcaeval` directory as the main evaluation (RE2-OB; add RE1-OB for more cases per fault).
