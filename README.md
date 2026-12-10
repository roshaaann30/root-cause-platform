<div align="center">

# Software Failure Intelligence

**Autonomous root-cause analysis and test-verified fixes for microservice systems**

Detects production incidents, pinpoints the service that caused them, proves it with logs and traces,
and writes a code fix that must pass the test suite in an isolated sandbox before a human can approve it.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![PyTorch](https://img.shields.io/badge/PyTorch-Geometric-EE4C2C?logo=pytorch&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-agent-1C3C3C)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![React](https://img.shields.io/badge/React-TypeScript-61DAFB?logo=react&logoColor=black)
![OpenTelemetry](https://img.shields.io/badge/OpenTelemetry-traces-F5A800?logo=opentelemetry&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)

</div>

![Investigation dashboard](docs/images/investigations.png)

---

## Overview

When a distributed system fails, engineers spend most of an incident working out *which* service caused it,
because errors spread from the faulty service to everything that calls it. This project automates that
investigation from start to finish:

1. **Observe:** five instrumented microservices emit OpenTelemetry traces, structured logs and metrics.
2. **Detect:** statistical and Isolation Forest detectors flag anomalies and open an incident.
3. **Localize:** a learned ranker (an MLP by default; GraphSAGE/GAT optional) ranks every service by its
   probability of being the origin.
4. **Investigate:** a LangGraph agent gathers evidence through read-only tools and writes a structured
   root-cause report. Every claim cites a real log, trace, metric or commit.
5. **Fix:** the agent proposes a minimal patch for code or configuration faults.
6. **Verify:** the patch runs against the unit and integration tests in a network-isolated sandbox, then
   through static analysis and hidden behavioural checks that a test-gaming patch cannot see.
   It is accepted only if all of them pass and nothing that passed before now fails.
7. **Approve:** an authenticated reviewer approves the fix in the dashboard. Approval creates a staging branch,
   never touches production, and is recorded in a tamper-evident audit log.

## Results

All numbers are measured on labelled failure injections. Full tables, ablations and error analysis are in
[`docs/results.md`](docs/results.md).

**Root-cause localization** was tested on 320 incidents across 40 simulated systems never seen in
training. Learned models show the mean ± std of 3 training seeds.

| Method | Top-1 accuracy | Top-3 accuracy |
|---|---|---|
| Random guess | 7.2% | 19.7% |
| Z-score sum (statistical) | 64.7% | 88.8% |
| Personalized PageRank (MicroRCA-style) | 82.8% | 95.0% |
| Deepest-anomalous graph heuristic | 84.7% | 94.1% |
| **GraphSAGE** | **97.3 ± 0.7%** | **98.5 ± 0.5%** |
| **GAT** | 96.6 ± 0.8% | 98.1 ± 0.6% |
| MLP (same features, no graph) | 97.1 ± 0.5% | 98.8 ± 0.6% |

**Incident detection** reaches precision 0.852, recall 0.881 and F1 0.867, with about 5 seconds mean delay.

**Agent evaluation on 114 live incidents** (runtime faults at three intensities, database outages, real bad
commits, misleading deploys, two-fault incidents; ground truth by construction). Evaluated agent: the deterministic
**rule-based offline investigator**. **No LLM run exists** (no API key was available); full report in
[`docs/AGENT_EVALUATION.md`](docs/AGENT_EVALUATION.md).

| Metric | Result (95 % CI) |
|---|---|
| Incidents detected | 110 / 114 (91–99 %), 0 false incidents |
| Correct root cause, top-1 (all incidents) | 96.5 % (91–99 %); MLP ranker alone 86.8 %, GraphSAGE alone 89.5 % |
| Correct remediation, code faults | 16 / 20 (58–92 %): every verified patch was a revert |
| **Unsafe actions** | **4 / 114**: on a commit that bundled a security fix with a bug, the agent's full revert passed every test and hidden check while removing the security control |
| Harmless deploys blamed or reverted | 0 / 12 |

The rule-based investigator's log patterns were written by the same author as the failure scenarios, so these
numbers show the pipeline works end to end, not that it generalizes. The public-benchmark evaluation
(Online Boutique, Train-Ticket) is implemented up to the cluster step but **blocked** in the build environment
([`docs/BENCHMARKS.md`](docs/BENCHMARKS.md)).

**Load test** (2 vCPU, everything on one machine, [`docs/LOAD_TESTING.md`](docs/LOAD_TESTING.md)): at 200 services the
API sustains 30 req/s at p95 40 ms with 0 errors; ≈85 req/s saturates the CPU. A worker killed mid-job had its
investigation recovered by another worker in ~9 s. The test also found and fixed an O(services) endpoint that
had capped the API at 22.7 req/s with 37 s p95.

> **Key finding.** Learned models beat the best non-learned method by about 12.6 points of Top-1 accuracy on the
> simulator, mostly on confounded failures. In a controlled 5-seed comparison a plain MLP with the same features
> matched GraphSAGE (−0.13 points, not significant) at 3.7× fewer parameters and ~4× faster inference, so the MLP is
> now the default ([`docs/ML_MODEL_COMPARISON.md`](docs/ML_MODEL_COMPARISON.md)). The graph does carry signal
> (scrambling the edges costs GraphSAGE 1.9 points), but the per-node features already capture it.

## Architecture

```mermaid
flowchart LR
  APP[5 microservices + DB<br/>OpenTelemetry] -->|traces, logs, metrics, deploys| ING[Ingestion]
  INJ[Failure injection<br/>runtime faults + real bad commits] --> APP
  GIT[(Git history)] --> ING
  ING --> PG[(PostgreSQL)]
  PG --> DET[Anomaly detection]
  DET --> GNN[MLP ranker; GraphSAGE / GAT optional<br/>fault localization]
  UI[FastAPI + React dashboard<br/>auth + RBAC] -->|enqueue| Q[(Durable job queue<br/>PostgreSQL)]
  Q --> W[Worker processes]
  GNN --> W
  W --> AG[LangGraph agent<br/>evidence-grounded]
  AG --> P[Patch generation]
  P --> SB[Rootless sandbox: tests +<br/>static analysis + hidden checks]
  SB --> UI
  UI --> APR[Authenticated approval<br/>→ staging branch + audit log]
```

## Key features

- **Evidence grounding enforced in code.** Each tool result is recorded in an evidence ledger. A report
  that cites a log, trace or commit the agent never retrieved, or one that does not exist, is rejected
  and sent back for correction.
- **Secure patch sandbox.** Patches run with no network access, as an unprivileged user, with host
  credentials and sockets hidden, under CPU, memory and time limits.
- **Safeguards against test gaming.** Patches that modify tests or build configuration are rejected before they
  run; static analysis blocks code that detects the test runner; hidden behavioural checks, run outside pytest and
  unreadable by the agent, catch obfuscated variants (both demonstrated by tests).
- **Authentication, RBAC and audit.** Viewer/reviewer/admin roles, revocable hashed tokens, CSRF-safe cookie sessions,
  reviewer identity taken from the credential, and a hash-chained, append-only audit log.
- **Durable work.** Investigations run on worker processes fed by a PostgreSQL job queue with leases, retries and
  idempotency; a killed worker's job is picked up by another.
- **Real failure scenarios.** Faulty deployments and bad configuration are injected as genuine git
  commits, alongside latency, error bursts, database outages, timeouts, CPU spikes and memory leaks.
- **Reproducible ML experiments.** Topology-disjoint train, validation and test splits, an
  out-of-distribution test set, ablation studies, multiple seeds and MLflow tracking.
- **Production-style engineering.** Locked dependencies (`uv.lock`, hashed), checksum-verified model artifacts,
  Alembic migrations, daily-partitioned telemetry with retention, typed code (mypy), ruff, tests on real PostgreSQL,
  non-root containers, and a CI pipeline with security scanning, SBOM and signed releases.

## Dashboard

| Overview | Service dependency graph |
|---|---|
| ![Overview](docs/images/overview.png) | ![Graph](docs/images/graph.png) |

| Fix verification | Model evaluation |
|---|---|
| ![Fixes](docs/images/fixes.png) | ![Evaluation](docs/images/evaluation.png) |

## Tech stack

| Area | Technologies |
|---|---|
| Machine learning | PyTorch (MLP), PyTorch Geometric (GraphSAGE, GATv2), scikit-learn (Isolation Forest), NumPy, pandas |
| AI agent | LangGraph, tool calling, structured outputs, Anthropic / OpenAI / offline providers |
| Backend | Python 3.12, FastAPI, Pydantic, SQLAlchemy, PostgreSQL, Alembic, server-sent events |
| Observability | OpenTelemetry, Prometheus, Grafana, structured JSON logging |
| Frontend | React, TypeScript, Vite, Tailwind CSS, Recharts, React Flow |
| MLOps & infra | MLflow, DVC, Docker, Docker Compose, GitHub Actions, Linux namespaces |

## Quick start

**Requirements:** Linux, Python 3.12, [uv](https://docs.astral.sh/uv/), Node.js 22, PostgreSQL 16, Git.

```bash
# 1. Install the exact locked dependencies
make install

# 2. Database and the first account (there are no default accounts)
export RCP_DATABASE_URL=postgresql+psycopg://rcp:<password>@localhost:5432/rcp
createdb rcp && make db
printf '%s\n' "<a 12+ character password>" | python -m rcp.cli users create admin --role admin --password-stdin

# 3. Train the models (~11 min on CPU; `make models-quick` for ~30 s). Models are build outputs, not in git.
make models

# 4. Build the dashboard and run the full demo
make dashboard
make demo

# 5. Start a worker and the API, then sign in at http://localhost:8000
make worker &
make serve
```

The demo starts the services, injects a faulty deployment, and follows it through detection,
investigation, patch generation and sandbox verification.

The platform runs **fully offline by default** using a deterministic, rule-based investigator. To use an
LLM, set `RCP_LLM_PROVIDER=anthropic` (or `openai`) and the matching API key in `.env`.

## Project structure

```
microservices/        Instrumented demo application (5 services) and its test suite
services/
  injection/          Failure scenarios, fault injection, load generator
  ingestion/          Trace, log, metric and git ingestion into PostgreSQL
  detection/          Anomaly detection, incident creation, localization
  investigation/      LangGraph agent, tools, evidence validation
  verification/       Sandbox, static analysis, hidden checks, verification, approval workflow
  api/                FastAPI backend, authentication, RBAC
  worker.py           Durable job queue worker
rcp/                  Config, database, models, job queue, partitions, security
ml/
  simulation/         Labelled failure dataset generator
  baselines/          Statistical detectors and graph heuristics
  gnn/                MLP, GraphSAGE and GAT models and training
  experiments/        Experiment suite, results, trained models
evaluation/           114-incident agent evaluation: catalog, oracles, runner, results
loadtest/             Load test harness and results
benchmarks/           Online Boutique / Train-Ticket fault catalogs (not yet run)
dashboard/            React frontend (+ vitest tests)
docs/                 Architecture, methodology, dataset, results, limitations
tests/                Unit, integration and end-to-end tests
```

## Testing

```bash
make test            # 101 platform tests + 74 microservice tests
make test-dashboard  # 23 dashboard tests
make test-e2e        # full live scenario: inject → detect → investigate → verify → approve
make lint            # ruff format/lint, mypy, TypeScript
```

Set `RCP_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/postgres` to run the integration tests on
real PostgreSQL with the production migrations (CI does; 10 tests are PostgreSQL-only). Measured 2026-12-10: 101/101
platform tests pass on PostgreSQL with 66 % line coverage; dashboard line coverage 46 %.

```bash
make eval            # 114-incident agent evaluation (~105 min)
make loadtest        # 10 / 50 / 200 services (~25 min)
make compare-models  # GNN vs MLP, 5 seeds (~12 min)
```

## Documentation

- [Architecture](docs/ARCHITECTURE.md): components, data model, agent workflow, API
- [Security](docs/SECURITY.md): threat model, auth, RBAC, audit log, containers, supply chain, residual risks
- [Database design](docs/DATABASE_DESIGN.md): job queue, partitioning, immutability, test strategy
- [Sandbox design](docs/SANDBOX_DESIGN.md): isolation, interpreter validation, anti-gaming layers
- [Agent evaluation](docs/AGENT_EVALUATION.md): 114 live incidents, 13 metrics, baselines
- [ML model comparison](docs/ML_MODEL_COMPARISON.md): GNN vs MLP, and why the MLP is the default
- [Load testing](docs/LOAD_TESTING.md): 10 / 50 / 200 services
- [Public benchmarks](docs/BENCHMARKS.md): Online Boutique / Train-Ticket status and blockers
- [Deployment](docs/DEPLOYMENT.md): setup, model artifacts, Docker Compose, configuration, operations, CI/CD
- [ML methodology](docs/ml-methodology.md), [dataset](docs/dataset.md), [results](docs/results.md),
  [limitations](docs/limitations.md)
- [Engineering audit](docs/ENGINEERING_AUDIT.md) and [changelog](docs/ENGINEERING_CHANGELOG.md) of the hardening pass

## Limitations

- Model accuracy is measured mainly on a purpose-built simulator; the live system has only 5 services.
- Only the rule-based investigator has been evaluated. It can fix bugs only by reverting the faulty change, which
  the evaluation shows is unsafe when a commit mixes a needed change with a bug. LLM providers are implemented but
  untested here (no API key).
- Containers, Docker Compose and the CI pipeline are written and statically validated but were not run in the build
  environment (no registry access); the public-benchmark evaluation is blocked for the same reason.

## Author

**Roshan**, B.Tech Electronics and Communication Engineering, SRM Institute of Science and Technology

[GitHub](https://github.com/roshaaann30)

## License

MIT
