# External validity: RCAEval

**Status: measured on RCAEval RE2-OB (90 cases, Online Boutique), 2026-12-12.** Trained models from
`make models`; nothing was tuned on these cases. Raw data: `evaluation/results/rcaeval-re2ob/`.

## Results

| Method | AC@1 | AC@3 | Avg@5 | Simulator top-1 |
|---|---|---|---|---|
| z-score sum (heuristic) | 0.50 | 0.77 | 0.73 | 64.7 % |
| graph PageRank (heuristic) | 0.48 | 0.63 | 0.62 | 82.8 % |
| MLP (production model) | 0.36 | 0.71 | 0.64 | 97.1 % |
| GraphSAGE | 0.37 | 0.52 | 0.54 | see results.md |
| GAT | 0.32 | 0.64 | 0.65 | 96.6 % |
| chance (11-13 services) | 0.09 | 0.27 | 0.27 | 7.2 % |

AC@1 by fault type (15 cases each, so roughly +/-25 points of uncertainty):

| Fault | MLP | z-score sum | PageRank |
|---|---|---|---|
| disk | 0.80 | 0.67 | 0.80 |
| mem | 0.67 | 0.60 | 0.60 |
| cpu | 0.27 | 0.47 | 0.40 |
| delay | 0.20 | 0.40 | 0.40 |
| socket | 0.13 | 0.53 | 0.47 |
| loss | 0.07 | 0.33 | 0.20 |

## What this shows

* The learned models do not transfer: the MLP falls from 97 % top-1 on the simulator to 36 %, below a z-score
  heuristic that needs no training. It still ranks the root cause in its top 3 in 71 % of cases.
* The gap depends on the fault: on resource faults (disk, mem) the MLP matches the heuristics; on network faults
  (delay, socket, loss) it is close to chance.
* The GNNs do not benefit from the real call graph (all 15 edges were present), which supports keeping them out
  of production.

## Why (hypotheses, not yet tested)

1. Network faults show up mostly as latency and errors at the callers. RCAEval has no p95/p99 (p90 stands in) and
   its error unit is undocumented, so these signals differ from what the simulator produced.
2. The simulator's fault signatures were designed by the same author as the model; real faults look different.
3. Test: re-run with alternative metric mappings (sensitivity analysis) and add RE1-OB for more cases per fault.

## How to run

```bash
pip install huggingface_hub
python - <<'PY'
from huggingface_hub import snapshot_download
snapshot_download(repo_id="phamquiluan/RCAEval", repo_type="dataset", allow_patterns="re2*", local_dir="data/rcaeval")
PY
make experiments                      # trains the MLP / GNN rankers on the simulator (~12 min CPU)
python -m evaluation.run_external_eval --cases data/rcaeval --out evaluation/results/rcaeval
```

Output: `cases.jsonl` (rank of the true root cause per case and method) and `summary.json` (AC@1, AC@3,
Avg@5 overall and per system/fault, next to the simulator's top-1 for the same methods). Cases without
ground truth or whose root cause has no metrics are listed as skipped, not dropped.

## What the adapter does

`ml/external/rcaeval.py` converts each case's per-second wide metrics into the platform's 5-second
`service_windows` and feeds them through the *same* feature and ranking code as live incidents, with
the onset at `inject_time.txt` and 20 windows of history. Tested on a synthetic case in the documented
layout (`tests/unit/test_rcaeval_adapter.py`) and checked by hand on the one real RCAEval-format file in
their repository (`legacy/simple_metrics.csv`: 11 services x 289 windows, plausible units).

## Why the numbers are expected to be lower than on the simulator (hypotheses, to be checked)

1. **Distribution shift.** The models were trained only on the project's own simulator (30-window episodes,
   one generative model of faults). Nothing about RCAEval's systems, load or fault types was seen in training.
2. **Missing signals.** RCAEval has no p95/p99 (p90 stands in for both), error series exist for only some
   services and their unit is undocumented, and there are no deployment events.
3. **No call graph for Sock Shop and Train Ticket.** The graph features (upstream/downstream anomaly) are
   empty there; only Online Boutique gets a topology, from its public architecture diagram.
4. **Fault types differ.** RE1/RE2 inject CPU, memory, disk, delay and loss into one container; RE3 injects
   code-level faults. The simulator's fault families overlap only partly.
5. **Scale.** Train Ticket has ~60 services; the simulator's topologies are smaller.

When the numbers exist they go in the README's results table as they are, including if they are close to the
random baseline.
