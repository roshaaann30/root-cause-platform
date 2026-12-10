# GNN versus MLP: does the graph neural network earn its place?

**Decision: the MLP is now the default localization model** (`RCP_LOCALIZATION_MODEL=mlp`). GraphSAGE and GAT
remain available as experimental options. Evidence below; raw numbers in
`ml/experiments/results/gnn_vs_mlp.json`, reproducible with `python -m ml.experiments.compare_gnn_mlp`
(about 12 minutes on 2 vCPUs).

## Protocol

| Aspect | Setting |
|---|---|
| Task | rank the nodes of an incident graph; the true root should be first (listwise loss over each graph) |
| Data | simulator incidents, topology-disjoint splits: train 960, val 240, test 320 (8–20 nodes), test_ood_large 160 (24–32 nodes, never seen sizes) |
| Features | identical for all models: 22 per-node features (robust z-scores and log-ratios of error/latency/traffic/resource vs the node's own baseline, recent deploy flag, node kind, log in/out degree), scaler fitted on train |
| Training | AdamW, cosine schedule, ≤ 80 epochs, early stopping on **validation** MRR (patience 15) |
| Tuning | grid hidden ∈ {32, 64} × layers ∈ {2, 3} per model, chosen on validation MRR (seed 0). Test data never used for selection |
| Seeds | 5 per final model |
| Control | GraphSAGE trained and tested on the same graphs with edges **randomly rewired** (same node and edge counts) |
| Statistics | mean ± std over seeds, t-based 95 % CI; paired McNemar exact test on top-1 per seed (same 320 episodes); paired bootstrap CI of the per-episode reciprocal-rank difference |
| Hardware | 2 vCPU, 7 GiB RAM, CPU-only PyTorch 2.15, 2026-12-10 |

Selected configurations: GraphSAGE 32×3, GAT 64×3, MLP 32×3, rewired GraphSAGE 32×2.

## Results (test split, mean ± std over 5 seeds)

| Model | Top-1 | Top-3 | MRR | ROC-AUC | Avg. precision | OOD top-1 | Params | Train s | Inference p50 / p95 |
|---|---|---|---|---|---|---|---|---|---|
| **MLP** | **97.4 ± 0.6 %** | 98.8 ± 0.6 % | 0.982 ± 0.004 | 0.9996 | 0.996 | 98.3 ± 0.5 % | **4,577** | **4.5** | **0.26 / 0.34 ms** |
| GraphSAGE | 97.3 ± 0.4 % | 98.4 ± 0.3 % | 0.980 ± 0.002 | 0.9992 | 0.995 | 98.5 ± 0.6 % | 17,057 | 8.2 | 1.02 / 1.27 ms |
| GAT | 96.5 ± 0.7 % | 98.2 ± 0.5 % | 0.976 ± 0.004 | 0.9991 | 0.993 | 98.3 ± 0.3 % | 29,569 | 7.1 | 1.36 / 1.90 ms |
| GraphSAGE, rewired edges | 95.4 ± 0.7 % | 98.1 ± 0.3 % | 0.969 ± 0.004 | 0.9985 | 0.988 | 98.4 ± 0.6 % | 11,777 | 7.7 | 0.76 / 1.02 ms |

Precision, recall and F1 at the decision the system makes (one predicted root per incident, one true root) all
equal top-1 accuracy, so they are not listed separately; ROC-AUC and average precision are computed over all
nodes pooled (root vs. not root).

## Statistical comparisons

| Comparison | Mean RR difference (95 % CI) | Seed-level paired t-test on top-1 | McNemar per seed (A-only / B-only correct, p) |
|---|---|---|---|
| GraphSAGE − MLP | −0.0018 (−0.0085, +0.0046) | p = 0.73 | 2/5 p=.45 · 3/6 p=.51 · 4/3 p=1 · 4/3 p=1 · 3/1 p=.63 |
| GAT − MLP | −0.0060 (−0.0130, +0.0005) | p = 0.11 | 3/6 · 3/11 (p=.057) · 2/2 · 2/4 · 3/4 |
| GraphSAGE − rewired GraphSAGE | **+0.0109 (+0.0038, +0.0192)** | **p = 0.010** | 5/4 · **8/0 p=.008** · **8/1 p=.039** · 9/3 · **8/0 p=.008** |

## What this shows

1. **The GNNs give no measurable advantage over the MLP.** The GraphSAGE–MLP difference is −0.13 points top-1 with
   a confidence interval spanning zero, no seed shows a significant McNemar difference, and the MLP is nominally
   ahead on MRR, ROC-AUC and average precision. GAT is, if anything, slightly worse.
2. **Graph structure is not useless, and the graph construction is sound.** Destroying the edges costs
   GraphSAGE 1.9 points top-1 (significant), and the rewired model overfits more (train MRR 1.000, gap 0.031 vs
   0.016). So the call graph built from CLIENT spans carries real information.
3. **Why the MLP matches anyway:** the features already encode the relational signal the task needs. Every
   feature is relative to the node's own baseline, and the node kind plus in/out degree tell the model where in
   the call chain a node sits. Fault propagation in this domain is mostly local (callers inherit callee
   symptoms), which per-node "is my error rate up more than my callees'?" style features capture without message
   passing. The dataset does not contain enough long-range relational structure for message passing to add
   information beyond that.
4. **Overfitting** is small and similar for the real models (train−test MRR gap 0.014–0.017) and all generalize to
   larger, unseen graph sizes (OOD top-1 98.3–98.5 %).
5. **Cost:** the MLP has 3.7× fewer parameters than GraphSAGE, trains ~1.8× faster and runs inference ~4× faster.

## Decision and consequences

* `rcp/config.py`: `localization_model = "mlp"` by default; detection stores rankings of all available models so the
  dashboard and the agent can still compare them; the offline investigator weights the configured primary model.
* The earlier README claim that graph neural networks drive localization is withdrawn; the README now reports the
  MLP as the default and this comparison as the reason.
* When the GNN would be worth revisiting: graphs where faults propagate several hops through nodes with weak local
  symptoms (asynchronous queues, retries with backoff), or features that no longer include per-node baselines.

## Caveats

* All of this is measured on the project's simulator. The live system has 5 services (7 nodes) and contributes no
  model-comparison data of its own; live accuracy is reported in [AGENT_EVALUATION.md](AGENT_EVALUATION.md).
* With 320 test episodes, differences below ~1 point are at the edge of what this test set can resolve; the
  conclusion is "no detectable advantage", not "proven equal".
