# External validity: RCAEval

**Status: adapter and harness ready, no numbers yet.** The RCAEval data is hosted on Hugging Face, Zenodo and
Figshare, none of which was reachable from the environment this work was done in, and the trained model
artifacts are not in the repository (`ml/experiments/artifacts` is gitignored). No result below is estimated.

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
