# ML methodology

Written so it can be lifted into the methods section of a paper. Measured results are in
[results.md](results.md); the dataset is described in [dataset.md](dataset.md).

## 1. Problem formulation

A system is a directed call graph `G = (V, E)` with an edge `u → v` when service `u` calls `v`. Telemetry is
aggregated into windows of `Δ = 5 s`, giving per-node metric series `m_v(t)` for error rate, mean/p50/p95/p99
latency, request volume, CPU and resident memory, plus a deployment indicator.

* **Detection.** For each window `t`, decide whether the system is in an incident using only windows `≤ t`.
* **Localization.** Given an incident with onset `t₀`, rank `V` so that the true origin `r` ranks first.
  Metrics: Top-k accuracy (k = 1, 3, 5), mean reciprocal rank, mean rank. Ties are broken pessimistically.

## 2. Features (shared by live and simulated data)

For each node, metric values in the current window block `C = [t₀, t₀+3)` are compared with the baseline block
`B = [0, t₀−1)`:

* robust z-score `(mean_C − median_B) / max(1.4826·MAD_B, floor_m)` for all eight metrics, signed-log transformed
  (latencies and volume are first log1p-transformed; floors avoid division by near-zero dispersion);
* absolute error-rate delta and current error rate; p50/p95 latency and volume log-ratios; memory slope;
* `deploy_recent` (a deployment in `[t₀−2, t₀+3)`); node kind one-hot; log in/out degree.

Unobserved metrics (e.g. databases have no host metrics) yield zero z-scores rather than imputed values.

## 3. Detectors

All compare window `t` with a trailing baseline `[t−12, t)`, so they run online.

| Detector | Score |
|---|---|
| Z-score | `max(z_err, z_p95, z_p99)` with robust z against the trailing window |
| Latency | log-ratio of p95 to trailing median, gated by a ≥ 15 ms absolute increase |
| Error rate | binomial z-test of the window error rate against the trailing rate |
| Isolation Forest | 200 trees over the 8-dim vector of signed-log rolling z-scores, fit on fault-free training episodes |

A node alarms when its score exceeds threshold `θ` for `k ∈ {1, 2}` consecutive windows; the system alarms if
any node does. `θ` and `k` are chosen by grid search on the **validation** split to maximize incident-level F1,
then frozen for test, OOD test and the live system.

**Incident-level evaluation.** Each maximal run of system alarms is one raised incident. It is a true incident if
it overlaps `[t₀, t₀+6]` (30 s); runs that start more than 6 windows after onset are neither credit nor penalty;
anything else (before onset, or in a fault-free episode) is a false incident. Precision = true / all raised
incidents; recall = fault episodes with a timely incident / fault episodes. Window-level P/R/F1 is also reported.

## 4. Localization models

**Baselines.** Random; max error-rate z; max p95 z; z-score sum; Isolation Forest outlierness of node feature
vectors (fit on fault-free nodes); *deepest anomalous* `a(v)·(1 − 0.9·max_{c ∈ callees(v)} a(c))`, where `a` is a
[0,1) anomaly strength from the strongest positive symptom; *personalized PageRank* (MicroRCA-style) whose walk
moves from callers towards anomalous callees, with weak backward edges and personalization ∝ `a`.

**GraphSAGE (directional).** Input MLP → 3 residual blocks. Each block computes
`h' = W_self·h + SAGE_callers(h) + SAGE_callees(h)` with separate parameters for messages from callers (along call
edges) and from callees (reversed edges), each SAGE using concatenated mean+max aggregation; then ELU, dropout 0.1,
LayerNorm. A 2-layer head outputs one logit per node.

**GAT.** Same backbone with GATv2 layers (4 heads) over forward ∪ reversed edges; a 2-dim edge attribute tells
attention which direction a message travelled.

**MLP (ablation).** Identical backbone with message passing replaced by per-node linear layers.

**Objective.** Listwise: softmax over the nodes of each incident graph and negative log-likelihood of the true
root, so outputs are calibrated as "probability that this service is the origin". AdamW (lr 3·10⁻³, weight decay
10⁻⁴), cosine schedule, gradient clipping at 2, batch of 32 graphs, ≤ 80 epochs, early stopping on validation MRR
(patience 15). Features are standardized with training-split statistics only.

## 5. Evaluation protocol and leakage prevention

* Splits are generated from **disjoint ranges of topology seeds**: no graph, service parameter set or fault
  instance from training appears in validation or test.
* An additional **OOD split** uses 24–32-node graphs, larger than any training graph (8–20).
* Thresholds, early stopping and model selection use validation only; test is touched once per model.
* Feature normalization statistics come from training data only.
* Localization is evaluated with the labelled onset (standard in RCA literature) **and** end to end, with onset
  taken from the selected detector; undetected incidents count as failures.
* The live system is never used for training or tuning. The agent and its tools cannot access labels.
* Learned models: 3 seeds (ablations: 2), mean ± std reported. All runs are logged to MLflow (SQLite backend under
  `mlruns/`) and mirrored to `ml/experiments/results/*-runs.jsonl`.

## 6. Ablations

Feature groups removed one at a time (deploy, resource, latency, errors); message direction (callers only,
callees only, undirected); graph removed (MLP).

## 7. Reproducibility

```bash
make experiments    # dataset (cached by config hash) + all models + error analysis + docs/results.md
make live-benchmark # 16 live runs on the real services, scored against ground truth
```

Determinism: every topology/episode is generated from a fixed seed; the dataset file name is a hash of the split
configuration and `SIMULATOR_VERSION`; torch/numpy seeds are set per training run. Wall-clock numbers in the live
benchmark vary with the host.
