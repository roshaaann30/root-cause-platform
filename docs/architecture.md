# Technical architecture

## 1. Components

```mermaid
flowchart LR
  subgraph prod["Production (target repo + live services)"]
    GW[gateway] --> CAT[catalog] --> INV[inventory] --> DB[(inventory-db)]
    GW --> ORD[orders] --> CAT
    ORD --> INV
    ORD --> PAY[payments]
  end
  INJ[Failure injection engine] -- chaos config / bad commits --> prod
  prod -- OTel spans, JSON logs, proc stats, deploy events --> TEL[(telemetry JSONL / OTLP)]
  TEL --> ING[Ingestion]
  GIT[(git history)] --> ING
  ING --> PG[(PostgreSQL evidence store)]
  PG --> DET[Anomaly detection] --> PG
  DET --> LOC[Localization: GraphSAGE / GAT / heuristics] --> PG
  PG --> AG[LangGraph agent + evidence ledger]
  AG -- read-only tools --> PG
  AG -- read_source / diffs --> GIT
  AG --> PATCH[Patch candidates] --> SBX[Sandbox verifier]
  SBX --> PG
  PG --> API[FastAPI + SSE] --> UI[React dashboard]
  UI -- approve --> STG[staging/* branch]
```

| Module | Path | Responsibility |
|---|---|---|
| Synthetic distributed app | `microservices/shopapp` | 5 FastAPI services + SQLite-backed `inventory-db`, OpenTelemetry tracing (W3C propagation), structured logs correlated by trace id, Prometheus metrics, 1 Hz process stats, chaos hooks. Has its own unit + integration test suite (74 tests). |
| Failure injection | `services/injection` | 8 labelled scenarios. Runtime faults via a polled chaos file; code faults as **real git commits** + redeploy. Writes ground truth to `data/labels` and the `fault_injections` table. |
| Ingestion | `services/ingestion` | Parses spans (re-parenting through dropped framework spans), structured and unstructured logs, process samples, deployments, git commits/diffs → normalized tables; aggregates 5 s per-service windows; discovers the dependency graph from CLIENT spans. |
| Detection | `services/detection`, `ml/baselines/detectors.py` | Streaming detectors (robust z-score, p95 latency ratio, binomial error-rate test, Isolation Forest) with thresholds calibrated offline; incident grouping, severity, anomaly persistence. |
| Localization | `ml/gnn`, `ml/baselines/localization.py` | GraphSAGE, GAT and MLP rankers trained on simulated incidents; statistical and graph heuristics as baselines. All results are stored per incident. |
| Investigation agent | `services/investigation` | LangGraph state machine, 11 read-only tools, evidence ledger + validator, provider abstraction (Anthropic, OpenAI, offline investigator), patch generation. |
| Verification | `services/verification` | Policy check, `git apply --check`, isolated baseline vs patched test runs, verdict, human approval → staging branch. |
| API | `services/api` | REST + server-sent events, Prometheus metrics, serves the built dashboard. |
| Dashboard | `dashboard` | React 19 + TypeScript + Vite + Tailwind 4 + Recharts + React Flow; six pages. |
| Experiments | `ml/simulation`, `ml/experiments` | Labelled dataset generator, experiment suite, MLflow tracking, error analysis. |

## 2. Data model (PostgreSQL, Alembic migration `074d2c5b69a6`)

Evidence (append-only): `services`, `dependencies`, `spans`, `logs`, `service_windows`, `commits`, `deployments`.
Detection: `anomalies`, `incidents`, `localization_results`.
Lifecycle: `investigations`, `investigation_steps` (live timeline), `patches`, `verification_runs`, `approvals`.
Ground truth: `fault_injections` (joined only by evaluation code and the "evaluation only" toggle in the UI).

Every citable artifact has a stable reference string: `log:<id>`, `trace:<trace_id>`, `span:<span_id>`,
`commit:<sha>`, `deploy:<id>`, `metrics:<service>`, `anomaly:<id>`, `localization:<method>`,
`file:<path>#L<a>-L<b>`.

## 3. Investigation workflow

```mermaid
stateDiagram-v2
  [*] --> bootstrap
  bootstrap --> agent
  agent --> tools: tool calls
  tools --> agent
  agent --> validate: submit_report
  agent --> budget_exhausted: budget hit
  budget_exhausted --> agent
  validate --> agent: rejected (≤3 attempts)
  validate --> fail: still invalid
  validate --> plan_fix: valid
  plan_fix --> propose_patch: code/config change with commit
  plan_fix --> finalize: runtime/infra fault
  propose_patch --> verify
  verify --> propose_patch: rejected, attempts left
  verify --> finalize: verified or exhausted
  finalize --> [*]
  fail --> [*]
```

**Grounding rules enforced in code (not just in the prompt):**

1. Tools are the only way to obtain evidence; each tool registers what it returned in the `EvidenceLedger`.
2. `validate_report` rejects any citation that is not in the ledger, any trace id / commit / log id that does not
   exist in the database, unknown services, fewer than three evidence items, or no alternative explanation.
3. Rejected reports go back to the agent with the exact violations; three failures end the investigation as
   `failed` rather than producing an unsupported answer.
4. Tools cannot read ground truth (checked by an AST test) and source access is confined to the repo tree.

**Providers.** `offline` (default) is a deterministic rule-based investigator that drives the same tools and
passes the same validator; it fuses localization rankings, trace error origin (or slowest self-time for latency
incidents), log origin (unhandled exceptions vs. propagated dependency failures) and change correlation.
`anthropic` / `openai` use tool calling with `submit_report` / `submit_patch` tools whose input schemas are the
Pydantic models, so outputs are structured. Patch candidates from the offline provider are reverts of the
suspicious commit, smallest first: the single hunk containing the failing line, the file, then all non-test files.

## 4. Verification and security model

| Threat | Control |
|---|---|
| Patch exfiltrates data / calls home | New network namespace (no interfaces) or `docker --network none` |
| Patch reads host credentials, `.env`, sockets | tmpfs over `/home`, `/root`, `/run`, `/mnt`, `/tmp`; runs as uid 65534 with `no_new_privs`; scrubbed environment |
| Runaway or fork-bombing tests | RLIMIT_AS / CPU / FSIZE / NOFILE / NPROC, wall-clock timeout with process-group kill, PID namespace |
| "Fixing" by editing tests (reward hacking) | Policy rejects any change under `tests/`, `conftest.py`, `pytest.ini`, build config; deletions; diffs > 80 changed lines |
| Patch silently breaks other behaviour | Baseline vs patched comparison: any previously passing test that now fails = rejection |
| Unreviewed change reaches production | Only `verified` patches can be approved; approval commits to a new `staging/*` branch through a temporary worktree; production branch and working tree are never modified (asserted by the e2e test) |
| Sandbox silently degraded | No unisolated fallback unless `RCP_SANDBOX_ALLOW_WEAK_ISOLATION=true`; the active backend is shown in the UI |

## 5. API summary

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/overview` | KPIs, traffic, model summary, recent incidents |
| GET | `/api/incidents`, `/api/incidents/{id}` | Incident list and detail (series, anomalies, localization, deployments) |
| GET | `/api/incidents/{id}/logs`, `/api/logs/{id}`, `/api/traces/{trace_id}` | Raw evidence |
| GET | `/api/graph?incident_id=` | Dependency graph with fault probability, health and failing edges |
| POST | `/api/incidents/{id}/investigate` | Start an investigation (background worker) |
| GET | `/api/investigations/{id}`, `/api/investigations/{id}/events` | Report + timeline; SSE live stream |
| GET/POST | `/api/patches/{id}`, `/verify`, `/approve`, `/decline` | Verification results and the human gate |
| GET | `/api/evaluation` | Experiment and live benchmark results |
| GET | `/metrics`, `/api/health` | Prometheus metrics, health (LLM provider + sandbox backend) |

## 6. Design decisions

* **Simulation for training, live system for validation.** Five services make Top-3 accuracy nearly meaningless
  (random = 60%), and a live run yields one labelled incident per ~85 s. The GNNs are trained on a request-level
  simulator with varied 8–32-node topologies and evaluated both on held-out simulated topologies and, without any
  fine-tuning, on the real services.
* **Shared feature schema.** Live ingestion and the simulator emit the same per-service window table, and all
  features are relative to each service's own pre-incident baseline, so a model trained on simulation transfers.
* **Code faults are real commits** so that change correlation, diffs, tracebacks into changed lines and patch
  verification are exercised against genuine artefacts.
* **Redis is not used.** Background work runs in an in-process worker pool and progress is persisted to Postgres
  (which also feeds SSE), so a second datastore added no capability at this scale.
* **Docker sandbox optional.** The namespace backend gives equivalent isolation without needing images, which also
  makes CI and restricted hosts work.
