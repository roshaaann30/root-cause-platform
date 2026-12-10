# Engineering audit

Audit of `root-cause-platform` at commit `45feffe` (the snapshot published on GitHub on 2026-12-09),
performed before any change in this hardening pass. Every finding below was checked against the code
or reproduced. Nothing here is taken on trust from the README.

## 1. Environment used for the audit

| Item | Value |
|---|---|
| OS | Linux x86_64, 2 vCPU, 7 GiB RAM, running as root |
| Python | 3.12.3 (venv at `.venv`, inside `/home`) |
| Dependencies | `pip install -e ".[ml,dev]"` resolved on 2026-12-10 (unpinned): scikit-learn 1.10.0, torch 2.15.0, torch-geometric 2.8.1 |
| PostgreSQL | 16, local server |
| Node | 22.23 |

## 2. Baseline results (before changes)

| Check | Result |
|---|---|
| `pytest tests` (platform) | **28 passed, 3 failed**, 1 deselected (e2e) |
| `pytest microservices/tests` | 74 passed |
| `ruff check .` | clean |
| `mypy rcp services ml` | clean |
| `npm run build` (dashboard) | builds |
| Frontend tests | none exist |

The three failures are real defects, not flaky tests (see D1 and D2).

## 3. Current architecture

```
microservices/shopapp   5 FastAPI services + SQLite "inventory-db", OTel traces/logs/metrics to files
services/injection      chaos faults + real "bad" git commits into a generated target repo (data/target_repo)
services/ingestion      telemetry files -> PostgreSQL (spans, logs, service_windows, commits, deployments)
services/detection      calibrated detectors (pickled) -> incidents; GNN/MLP + heuristics -> rankings
services/investigation  LangGraph loop: provider.step() <-> read-only tools -> evidence validator -> patch
services/verification   policy check -> sandbox (namespaces / docker) baseline-vs-patched pytest -> approval
services/api            FastAPI, ThreadPoolExecutor(2) for investigations and re-verification, SSE
ml/                     simulator, features, baselines, GraphSAGE/GAT/MLP rankers, experiment suite
dashboard/              React 19 + Vite + TypeScript, no tests
```

Investigation-to-approval flow, as traced through the code:

1. `POST /api/incidents/{id}/investigate` creates an `Investigation` row and submits `run_investigation`
   to an in-process `ThreadPoolExecutor`.
2. `InvestigationRunner` runs the LangGraph state machine. With the default `RCP_LLM_PROVIDER=offline`,
   `OfflineInvestigator.step()` is a fixed sequence of rule-based tool calls, regex signal fusion and a
   templated report.
3. If the report names a commit and a remediation of `patch`/`config_change`, `OfflinePatcher` produces
   **reverse diffs of that commit** (hunk-level revert, file-level revert, whole-commit revert).
4. `verify()` runs the target repo's own `tests/unit` and `tests/integration` on baseline and patched
   trees inside the sandbox.
5. `POST /api/patches/{id}/approve` with body `{"reviewer": "<any string>"}` commits the patch to a
   `staging/*` branch and records an `Approval` row.

## 4. Verified defects

| ID | Severity | Finding | Evidence |
|---|---|---|---|
| D1 | P0 | **Committed scikit-learn pickles are incompatible with the installed version.** `detectors.pkl` and `isolation_forest_localizer.pkl` were written by scikit-learn **1.9.1**; the unpinned install resolved **1.10.0**, and unpickling the IsolationForest raises `TypeError: __cinit__() takes exactly 4 positional arguments`. Detection, and therefore the API test, crashes. | `tests/integration/test_detection_api.py` 2 failures; `_sklearn_version` bytes inside the pickles |
| D2 | P0 | **Sandbox silently runs the wrong Python.** The namespace sandbox mounts tmpfs over `/home`, `/root`, `/run`, `/mnt`, `/tmp`. When the platform's venv lives under `/home` (the normal case for a developer), `PATH` still lists `.venv/bin` first but the directory is now empty, so `python3` resolves to `/usr/local/bin/python3` (3.13, without the app's dependencies). Tests then fail for environmental reasons and a correct patch is rejected. No check warns about this. | `test_revert_patch_is_verified_and_bad_patch_rejected` fails; inside the sandbox `sys.executable` is `/usr/local/bin/python3 3.13.18` |
| D3 | P0 | **Reviewer identity is caller-supplied.** `/approve` and `/decline` accept `{"reviewer": str}`. There is no authentication on any endpoint, so anyone who can reach the API can approve as anyone. | `services/api/main.py` `Decision` model |
| D4 | P0 | **No authentication or authorization anywhere.** Investigation start, re-verification and approval are open, as is all telemetry (logs may contain sensitive data). | `services/api/main.py` |
| D5 | P0 | **Approval history is not tamper-evident** and records no actor identity beyond the free-text name. Rows can be updated or deleted without trace. | `rcp/models.py` `Approval` |
| D6 | P0 | **Model loading executes arbitrary code.** `pickle.load` on `detectors.pkl` and `torch.load(..., weights_only=False)` on `.pt` files, with no integrity check. A replaced artifact means code execution in the API. | `services/detection/models.py`, `ml/gnn/train.py` |
| D7 | P0 | **Dependencies are unpinned.** Only lower bounds (`>=`) in `pyproject.toml`; no lockfile. D1 is a direct consequence. Docker images also install unpinned packages. | `pyproject.toml`, Dockerfiles |
| D8 | P0 | **Binary model artifacts are committed to git** (6 files, ~6.2 MB) with no metadata about library versions. | `ml/experiments/artifacts/*` |
| D9 | P0 | **README live results overstate the agent.** All 16 live runs used the deterministic `offline-heuristic` provider (the default), not an LLM. The "4/4 fixed" are the 2 code-fault scenarios × 2 repeats, and every verified patch is a **revert** of the injected commit produced by `OfflinePatcher`, which can only revert. The regex rules in `offline.py` (`dependency call failed`, `could not connect to`, `connection pool exhausted`) match log strings written by the same project's chaos layer, so 16/16 does not show generalization. No LLM run is recorded anywhere in the repo. | `ml/experiments/results/live_benchmark.json`; `services/investigation/offline.py` |
| D10 | P1 | **Investigations are lost on crash.** Work runs in an in-process `ThreadPoolExecutor(max_workers=2)`. If the API process dies, `queued`/`running` rows stay in that state forever; there is no retry, lease or recovery. Re-verification jobs have no DB record at all until they finish. | `services/api/deps.py`, `services/api/main.py` |
| D11 | P1 | **Duplicate-investigation check is racy.** The "already running?" check and the insert are not atomic; two concurrent POSTs create two investigations. | `investigate()` |
| D12 | P1 | **Approval is racy.** Two concurrent approvals of the same patch can both pass the status check and both create staging branches. No row lock. | `services/verification/approval.py` |
| D13 | P1 | **Platform tests run only on SQLite.** `tests/conftest.py` forces SQLite even in CI, so PostgreSQL behavior (JSONB, `ON CONFLICT`, locking, migrations) is never tested. CI runs `alembic check` against Postgres but no tests. | `tests/conftest.py` |
| D14 | P1 | **API container runs as root with `CAP_SYS_ADMIN`, `seccomp:unconfined`, `apparmor:unconfined`** so the namespace sandbox can work. A compromise of the API is a compromise of the host-equivalent container. | `docker-compose.yml`, `api.Dockerfile` |
| D15 | P1 | **Test-gaming protection is a single path filter.** Patches may not touch `tests/` or build files, but nothing stops a patch from detecting pytest (`"pytest" in sys.modules`, `PYTEST_CURRENT_TEST`) and behaving differently. The agent can read the very tests used for verification via `read_source`. There is no hidden or independent validation. | `services/verification/verifier.py` |
| D16 | P1 | **No frontend tests.** | `dashboard/package.json` |
| D17 | P1 | **No security scanning, SBOM or image signing in CI.** | `.github/workflows/ci.yml` |
| D18 | P2 | `logs` and `spans` are unbounded append-only tables with no retention. | `rcp/models.py` |
| D19 | P2 | Grafana runs with anonymous access; Postgres uses `rcp/rcp` credentials in compose. Acceptable for a local demo, not for any shared deployment. | `docker-compose.yml` |
| D20 | P2 | The GNN's value is unproven: the repo's own results show the MLP (no graph) within noise of GraphSAGE (97.1 ± 0.5 vs 97.3 ± 0.7 Top-1), yet GraphSAGE is the default. | `docs/results.md` |

## 5. Existing strengths (kept)

- Evidence ledger: reports citing evidence the agent never retrieved are rejected in code.
- Ground-truth labels are never reachable from agent tools.
- Sandbox design (namespaces, no network, nobody uid, rlimits, scrubbed env) is sound apart from D2.
- Verification compares baseline vs patched runs and rejects regressions.
- Topology-disjoint ML splits, multi-seed results, an honest limitations section.
- Clean ruff and mypy.

## 6. Missing infrastructure

- No lockfile, no model artifact metadata, no job queue, no auth, no audit log.
- No load-testing harness, no LLM evaluation dataset, no public-benchmark integration.
- No container registry credentials, no LLM API key, no Kubernetes cluster in this environment.
  Docker can run here but Docker Hub image pulls are not available to this environment (see Phase 2 notes).

## 7. Dependencies between improvements

```
lockfile ──► model metadata / compatibility ──► detection tests pass
sandbox interpreter fix ──► verification tests pass ──► hidden validation layer
users + tokens ──► RBAC ──► authenticated approvals ──► audit hash chain
PostgreSQL test harness ──► job queue concurrency tests ──► partitioning tests
job queue + worker process ──► API no longer needs the sandbox ──► rootless API container
honest evaluation harness ──► LLM evaluation (needs API key) ──► README results
```

## 8. Implementation order

1. Lockfile and pinned installs; model artifacts out of git with metadata, checksums, safe loading.
2. Sandbox: explicit, validated interpreter that is visible inside the namespace; fail loudly.
3. Users, hashed passwords, opaque revocable tokens, RBAC, server-derived reviewer, hash-chained audit log.
4. README and results corrected.
5. PostgreSQL-backed job queue with leases, retries, idempotency and a worker process.
6. PostgreSQL integration test harness on real migrations.
7. Daily partitioning of `logs` and `spans` with automation and retention.
8. Worker/API split so the API runs as non-root without added capabilities.
9. Independent patch validation: static analysis + hidden behavioral checks run outside pytest.
10. Frontend tests; CI security scanning, SBOM, signing workflow.
11. Evaluation frameworks (incident suite, load test, GNN vs MLP) with only measured numbers.

The outcome of each step is recorded in [ENGINEERING_CHANGELOG.md](ENGINEERING_CHANGELOG.md).
