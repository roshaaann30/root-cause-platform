# Engineering changelog (hardening pass, 2026-12-10)

Starting point: commit `45feffe`, audited in [ENGINEERING_AUDIT.md](ENGINEERING_AUDIT.md) (baseline: 28 passed,
3 failed). Each entry lists what changed, the evidence, and its status.

| # | Commit | Change | Evidence | Status |
|---|---|---|---|---|
| 1 | `bf2e24a` | Engineering audit | 20 verified findings, 3 reproduced failures | Done |
| 2 | `10194bb` | `uv.lock` + hashed `requirements/*.txt`; bounded direct deps; model binaries removed from git; sidecar metadata, SHA-256 and library-version checks before loading; `torch.load(weights_only=True)`; `rcp models verify`; `make models` | `tests/unit/test_model_artifacts.py` (incl. the 1.9.1→1.10 pickle case); legacy artifacts refused | Implemented + tested |
| 3 | `b8e7def` | Sandbox runs an explicit interpreter by absolute path, re-exposes its prefix read-only, preflight probe inside the sandbox, `error` instead of a verdict on mismatch; rootless nested-userns mode | `tests/integration/test_sandbox.py` (10 tests incl. running as an unprivileged uid) | Implemented + tested |
| 4 | `6776159` | Accounts, scrypt, opaque hashed tokens, lockout, RBAC, server-derived reviewer, row-locked approvals, hash-chained append-only audit log, PostgreSQL test harness on real migrations | `tests/integration/test_auth_rbac.py` (15 tests incl. concurrent approval race, tamper detection) | Implemented + tested |
| 5 | `abfd845` | Dashboard sign-in, cookie session + CSRF header, no reviewer-name field, role-aware actions | vitest (commit 11) | Implemented + tested |
| 6 | `954e962` | Durable PostgreSQL job queue (SKIP LOCKED, leases, heartbeats, fencing, backoff, idempotency), `rcp worker`, API no longer runs work in-process | `tests/integration/test_job_queue.py` (12 tests incl. SIGKILLed worker process, 8-way concurrent claim) | Implemented + tested |
| 7 | `40515bd`, `e4e9488` | Daily partitioning of `logs`/`spans`, default-partition rescue, retention, maintenance, metrics | `tests/integration/test_partitions.py` (6 tests incl. pruning via EXPLAIN) | Implemented + tested |
| 8 | `0942dcc` | Non-root platform image, API/worker split, worker seccomp profile, internal network, no default passwords, per-service env | `docker compose config`; rootless sandbox tested on host | Implemented; containers **not run** (no registry access) |
| 9 | `98f8c1c` | Static analysis + hidden behavioural checks against test-aware patches | `tests/integration/test_patch_gaming.py`: a pytest-detecting patch previously **verified** is now rejected by each layer independently | Implemented + tested |
| 10 | `b93e291` | 23 frontend behavioural tests (vitest + Testing Library) | `npm test`; mutation check: re-adding the reviewer field fails 2 tests | Implemented + tested |
| 11 | `e50cac3` | Untrusted JUnit handling (size, DTD, symlink, exit-status agreement), sandbox-root ownership check, checksum-verified dataset cache, default DB password removed; security scan reports | `tests/unit/test_verification_hardening.py`; `reports/security/` | Implemented + tested |
| 12 | `201adc4`, `027a1ae` | `ruff format` applied (mechanical), blame-ignore file | CI format gate | Done |
| 13 | `75f8f4c` | CI: lock/format/lint/types, PostgreSQL tests with coverage, migrations round-trip, e2e, dashboard tests, pip-audit, npm audit, bandit, gitleaks, licenses, hadolint, CodeQL, container runtime assertions, Trivy, SBOM, signed GHCR releases; actions pinned by SHA | `actionlint` clean | Configured, **not executed** (needs GitHub) |
| 14 | `aa79f9d` | e2e test approves as an authenticated account | live e2e passes on PostgreSQL | Tested |
| 15 | `ce1e97d` | Controlled GNN vs MLP comparison; MLP default; 114-incident evaluation framework with oracles; new code-fault scenarios (incl. a security fix bundled with a regression); load-test harness | `ml/experiments/results/gnn_vs_mlp.json`; oracle self-check | Implemented; results in AGENT_EVALUATION.md / LOAD_TESTING.md |
| 16 | `6ef6347` | OTLP/JSON ingestion adapter (the compose collector output was never ingested before); Chaos Mesh catalogs for Online Boutique / Train-Ticket | `tests/unit/test_otlp_adapter.py` | Adapter tested; benchmarks **blocked** |

Later commits in this pass (evaluation results, load-test results, README) are listed in the final report.

## Behaviour changes that affect users

* **Every API route now requires authentication.** Create the first admin with `rcp users create`.
* `POST /api/patches/{id}/approve|decline` reject a `reviewer` field (422). The reviewer is the signed-in user.
* Investigations and re-verifications are executed by `rcp worker` processes (or `RCP_EMBEDDED_WORKER=true` in
  development). `make serve` alone no longer runs them.
* Model artifacts are no longer in git: run `make models` (or `make models-quick`).
* The default localization model is the MLP (`RCP_LOCALIZATION_MODEL=graphsage` restores the old behaviour).
* `RCP_DATABASE_URL` has no default password.
* The API container no longer has `CAP_SYS_ADMIN`; patch verification runs in the separate worker container.
