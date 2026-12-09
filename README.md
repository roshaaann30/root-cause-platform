# Software Failure Intelligence

**Autonomous root-cause analysis and verified fixes for distributed systems.**

A working end-to-end platform. It runs a real five-service application instrumented with OpenTelemetry and
injects labelled failures into it, including real bad commits. It then detects the incident, localizes the
faulty service with graph neural networks, and investigates with an evidence-grounded LangGraph agent. Finally it
writes a patch and verifies that patch with the project's own tests in a network-isolated sandbox. The
dashboard shows every step.

![Investigation view](docs/images/investigations.png)

```
$ make demo
[ 5] Anomaly detection opened 1 incident(s)
     #23 [critical] Elevated errors on gateway, orders, payments
[ 6] Fault localization (GNN fault probabilities and graph baselines)
     graphsage                payments=1.000, orders=0.000, gateway=0.000
[ 7] suspect: payments  category: code_change  confidence: 0.95 (high)  tool calls: 11
[ 8] Evidence chain (every reference was returned by a tool and validated against the database)
     - log:73834        payments logs unhandled exception: KeyError: 3
     - trace:0254574d…  deepest failing span in trace is payments 'POST /charge'
     - deploy:130       payments was redeployed 1s before onset with commit 6ba60dac 'feat(payments): …'
     - file:shopapp/payments/pricing.py#L31-L46  exception raised at pricing.py:43 in compute_charge()
[10] Sandbox (linux-namespaces): unit 38 passed / 10 failed -> 48 / 0; integration 17 / 9 -> 26 / 0
[12] Verdict: PASSED - all 74 tests pass; fixed 19 test(s) that failed on the baseline; no regressions
Ground truth (evaluation only): payments / faulty_deployment.  Agent was CORRECT.  Total 83s.
```

## Results (all measured, see [docs/results.md](docs/results.md))

**Localization on held-out simulated systems.** 320 incidents on 40 unseen topologies of 8–20 services, plus 160
incidents on larger 24–32-service graphs. Learned models are the mean ± std of 3 seeds.

| Method | Top-1 | Top-3 | Larger graphs, Top-1 |
|---|---|---|---|
| Random | 7.2% | 19.7% | 6.2% |
| Z-score sum (statistical) | 64.7% | 88.8% | 67.5% |
| Personalized PageRank (MicroRCA-style) | 82.8% | 95.0% | 89.4% |
| Deepest-anomalous graph heuristic | 84.7% | 94.1% | 88.8% |
| **GraphSAGE** (directional) | **97.3 ± 0.7%** | **98.5 ± 0.5%** | 98.3 ± 0.4% |
| **GAT** (GATv2) | 96.6 ± 0.8% | 98.1 ± 0.6% | 98.3 ± 0.4% |
| MLP, same features, **no graph** | 97.1 ± 0.5% | 98.8 ± 0.6% | 98.1 ± 0.6% |

The learned rankers beat the best heuristic by about 12.6 points of Top-1. **The graph itself is not what
helps:** a feature-identical MLP does just as well. On plain single-node faults the heuristics are within about
one point of the learned models. The learned models win on confounded failures: when a bad deploy floods a
dependency, the heuristics get 12.5% Top-1 and GraphSAGE gets 100%. With a noisy co-located neighbour, the
heuristics get 63% and GraphSAGE 89%.

**Incident detection.** On the same test split the robust z-score detector scores precision 0.852, recall 0.881
and F1 0.867, with a 5 s mean delay. Thresholds were tuned on validation only. Slow memory leaks are the main miss
(30% recall).

**Live system.** 16 runs: 8 scenarios × 2, with models trained only on simulation.

* 16/16 faults were detected, with 0 false incidents.
* GraphSAGE ranked the true origin first in 16/16 runs, against 14/16 for the deepest-anomalous heuristic.
* The agent named the right origin in 16/16 investigations.
* All 4 code and config faults got a sandbox-verified fix.
* The slowest investigation took 8.4 s.

This is a small 6-node system with strong faults, so read it as "it works end to end on a real system", not as an
accuracy estimate. The 95% lower bound is 79%.

| Target | Goal | Measured |
|---|---|---|
| Top-3 fault localization | ≥ 80% | 98.5% (simulated), 100% (live, 6 nodes) |
| Detection precision / recall | ≥ 0.85 / ≥ 0.85 | 0.852 / 0.881 (incident level) |
| Automated test pass rate of patches | measure | 4 of 4 candidates verified |
| Investigation latency | < 15 min | max 8.4 s (offline agent) |
| Human fix acceptance | ≥ 70% | **not measured**: needs real reviewers. The platform records every decision and reports the rate. |

## How it works

```mermaid
flowchart LR
  APP[5 microservices + DB<br/>OpenTelemetry] -->|spans, logs, metrics, deploys| ING[Ingestion]
  INJ[Failure injection<br/>runtime faults + real bad commits] --> APP
  GIT[(git)] --> ING
  ING --> PG[(PostgreSQL)]
  PG --> DET[Detectors<br/>z-score · latency · error-rate · iForest]
  DET --> GNN[GraphSAGE / GAT<br/>+ graph baselines]
  GNN --> AG[LangGraph agent<br/>11 read-only tools · evidence ledger]
  AG --> P[Patch candidates] --> SB[Sandbox: netns, nobody,<br/>rlimits, tmpfs over secrets]
  SB --> UI[FastAPI + React dashboard] --> APR[Human approval → staging branch]
```

* **Evidence grounding is enforced in code.** Each tool registers what it returned in a ledger. A report that
  cites anything the tools did not return is rejected and sent back with the exact violations. This includes
  trace ids, log ids or commits that are missing from the database, and any service the report invents. Tools
  cannot read ground-truth labels, and an AST test checks this.
* **Verification compares tests before and after the patch.** A patch is accepted only if every unit and
  integration test passes and no previously passing test now fails. Patches that touch tests, build config or more
  than 80 lines are rejected before they run, which blocks "fixing" by editing the tests.
* **The sandbox runs patches in isolation.** Each run gets a new network namespace (no network), PID and mount
  namespaces, and tmpfs over `/home`, `/root`, `/run` and `/tmp`, so credentials, `.env` files and sockets are
  invisible. It runs as uid 65534 with no new privileges, CPU, memory, file and process limits, a wall-clock kill
  and a scrubbed environment. A Docker backend (`--network none --read-only --cap-drop ALL`) is used when its image
  exists. The sandbox never falls back to unisolated execution.
* **Approval never touches production.** A verified patch is committed to a new `staging/*` branch through a
  temporary worktree. The e2e test asserts that the production HEAD and working tree are unchanged.

Details: [architecture](docs/architecture.md) · [ML methodology](docs/ml-methodology.md) ·
[datasets](docs/dataset.md) · [results](docs/results.md) · [limitations](docs/limitations.md) ·
[deployment](docs/deployment.md)

## Quick start

Requirements: Linux, Python ≥ 3.12, Node 22, PostgreSQL 16 and git. The sandbox also needs root or user
namespaces.

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
make install                 # Python package (+ML, dev extras) and dashboard deps
createdb rcp && make db      # Alembic migrations (RCP_DATABASE_URL, default postgresql://rcp:rcp@localhost/rcp)
make experiments             # ~12 min CPU: dataset, models, calibrated thresholds, docs/results.md
                             #   (or `make experiments-quick`, ~30 s, for a smoke version)
make dashboard               # build the UI
make demo                    # the full lifecycle on a real bad deploy (~90 s)
make serve                   # dashboard + API on http://localhost:8000
```

To try other failures, run `rcp scenarios`, then `python scripts/demo.py --scenario inventory-pool-misconfig`.
To run every scenario and score the pipeline, run `make live-benchmark`.

**LLM agent.** The default `offline` provider is a deterministic, rule-based investigator. It drives the same
tools, the same validator and the same sandbox, so the platform runs with no API key. To use an LLM, set
`RCP_LLM_PROVIDER=anthropic` (or `openai`) and the matching `RCP_*_API_KEY`. The agent then plans its own tool
calls and writes patches, including non-revert fixes. The LLM providers are implemented but were not run while
building this, because no key was available.

**Tests.** `make test` runs 31 platform tests and the 74-test suite of the shop app. `make test-e2e` runs the
full live scenario, and `make lint` runs ruff, mypy and tsc. All of these pass.

## Repository layout

```
microservices/shopapp   5 FastAPI services, OTel tracing, JSON logs, Prometheus, chaos hooks (+ their tests)
services/injection      scenarios, fault engine, live runner + load generator, target-repo bootstrap
services/ingestion      span/log/git parsers, window aggregation, Postgres loader
services/detection      live detection, incidents, localization (loads trained artifacts)
services/investigation  LangGraph agent, tools, evidence ledger/validator, providers, offline investigator
services/verification   sandbox backends, verifier, approval → staging
services/api            FastAPI (REST + SSE + /metrics), serves the dashboard
ml/simulation           topology + request-level failure simulator, dataset splits
ml/baselines ml/gnn     detectors, heuristics, GraphSAGE / GAT / MLP
ml/experiments          experiment suite, MLflow tracking, error analysis, results + artifacts
dashboard               React + TypeScript + Vite + Tailwind + Recharts + React Flow
infrastructure          Dockerfiles, Prometheus, Grafana, OTel Collector
alembic                 database migrations
tests                   unit / integration / e2e
```

## What is not done or not verified here

* Docker Compose, Grafana, the OTel Collector and the Docker sandbox backend are written but were **not run**,
  because the build environment could not pull container images. Everything else was run.
* The localization benchmark is a simulator designed for this project. The size of the learned-model advantage
  depends on its share of confounded faults (about 20%). See [limitations](docs/limitations.md).
* Redis is not used. An in-process worker plus Postgres-persisted progress was enough here; see the architecture
  doc.
