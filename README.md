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
3. **Localize:** graph neural networks rank every service by its probability of being the origin.
4. **Investigate:** a LangGraph agent gathers evidence through read-only tools and writes a structured
   root-cause report. Every claim cites a real log, trace, metric or commit.
5. **Fix:** the agent proposes a minimal patch for code or configuration faults.
6. **Verify:** the patch runs against the unit and integration tests in a network-isolated sandbox.
   It is accepted only if all tests pass and nothing that passed before now fails.
7. **Approve:** a human reviews the fix in the dashboard. Approval creates a staging branch and never
   touches production.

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

**Live system** results come from 16 real failures (8 scenarios × 2) injected into the running services:

| Metric | Result |
|---|---|
| Incidents detected | 16 / 16, with 0 false alarms |
| Correct root cause ranked first (GraphSAGE) | 16 / 16 |
| Agent identified the correct root cause | 16 / 16 |
| Code and config faults fixed with a test-verified patch | 4 / 4 |
| Slowest investigation | 8.4 seconds |

> **Key finding.** Learned models beat the best non-learned method by about 12.6 points of Top-1 accuracy.
> Most of that gain is on confounded failures, where the most visibly broken service is not the true cause.
> A plain MLP with the same features matches the GNNs, so the improvement comes from learned feature
> combinations rather than graph structure. This is reported openly in
> [`docs/limitations.md`](docs/limitations.md).

## Architecture

```mermaid
flowchart LR
  APP[5 microservices + DB<br/>OpenTelemetry] -->|traces, logs, metrics, deploys| ING[Ingestion]
  INJ[Failure injection<br/>runtime faults + real bad commits] --> APP
  GIT[(Git history)] --> ING
  ING --> PG[(PostgreSQL)]
  PG --> DET[Anomaly detection]
  DET --> GNN[GraphSAGE / GAT<br/>fault localization]
  GNN --> AG[LangGraph agent<br/>evidence-grounded]
  AG --> P[Patch generation]
  P --> SB[Isolated sandbox<br/>test verification]
  SB --> UI[FastAPI + React dashboard]
  UI --> APR[Human approval<br/>→ staging branch]
```

## Key features

- **Evidence grounding enforced in code.** Each tool result is recorded in an evidence ledger. A report
  that cites a log, trace or commit the agent never retrieved, or one that does not exist, is rejected
  and sent back for correction.
- **Secure patch sandbox.** Patches run with no network access, as an unprivileged user, with host
  credentials and sockets hidden, under CPU, memory and time limits.
- **Safeguards against test gaming.** Patches that modify tests or build configuration are rejected
  before they run.
- **Real failure scenarios.** Faulty deployments and bad configuration are injected as genuine git
  commits, alongside latency, error bursts, database outages, timeouts, CPU spikes and memory leaks.
- **Reproducible ML experiments.** Topology-disjoint train, validation and test splits, an
  out-of-distribution test set, ablation studies, multiple seeds and MLflow tracking.
- **Production-style engineering.** Alembic migrations, typed code (mypy), linting (ruff), CI, Docker
  Compose, and Prometheus and Grafana monitoring.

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
| Machine learning | PyTorch, PyTorch Geometric (GraphSAGE, GATv2), scikit-learn (Isolation Forest), NumPy, pandas |
| AI agent | LangGraph, tool calling, structured outputs, Anthropic / OpenAI / offline providers |
| Backend | Python 3.12, FastAPI, Pydantic, SQLAlchemy, PostgreSQL, Alembic, server-sent events |
| Observability | OpenTelemetry, Prometheus, Grafana, structured JSON logging |
| Frontend | React, TypeScript, Vite, Tailwind CSS, Recharts, React Flow |
| MLOps & infra | MLflow, DVC, Docker, Docker Compose, GitHub Actions, Linux namespaces |

## Quick start

**Requirements:** Linux, Python 3.12+, Node.js 22, PostgreSQL 16, Git.

```bash
# 1. Install dependencies
pip install torch --index-url https://download.pytorch.org/whl/cpu
make install

# 2. Set up the database
createdb rcp && make db

# 3. Train and evaluate the models (~12 min on CPU; use `make experiments-quick` for ~30 s)
make experiments

# 4. Build the dashboard and run the full demo
make dashboard
make demo

# 5. Open the dashboard at http://localhost:8000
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
  verification/       Sandbox, patch verification, approval workflow
  api/                FastAPI backend
ml/
  simulation/         Labelled failure dataset generator
  baselines/          Statistical detectors and graph heuristics
  gnn/                GraphSAGE, GAT and MLP models and training
  experiments/        Experiment suite, results, trained models
dashboard/            React frontend
docs/                 Architecture, methodology, dataset, results, limitations
tests/                Unit, integration and end-to-end tests
```

## Testing

```bash
make test        # platform tests + 74 microservice tests
make test-e2e    # full live scenario: inject → detect → investigate → verify → approve
make lint        # ruff, mypy, TypeScript
```

## Documentation

- [Architecture](docs/architecture.md): components, data model, agent workflow, security model
- [ML methodology](docs/ml-methodology.md): features, models, training and evaluation protocol
- [Dataset](docs/dataset.md): how the labelled failure data is generated
- [Results](docs/results.md): every measured number, ablations, error analysis
- [Limitations](docs/limitations.md): what is not proven yet, and future work
- [Deployment](docs/deployment.md): local setup, Docker Compose, configuration, CI

## Limitations

- Model accuracy is measured mainly on a purpose-built simulator; the live system has only 6 services.
- The default offline agent can fix bugs only by reverting the faulty change. New-code fixes require
  the LLM provider.
- Docker Compose, Grafana and the Docker sandbox backend are included but have not yet been tested
  end to end.

## Author

**Roshan**, B.Tech Electronics and Communication Engineering, SRM Institute of Science and Technology

[GitHub](https://github.com/roshaaann30)

## License

MIT
