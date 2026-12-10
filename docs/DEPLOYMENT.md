# Deployment and operations

## 1. Local development (what this repository was verified with)

Requirements: Linux, Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22, PostgreSQL 16, git. The namespace
sandbox needs root or unprivileged user namespaces (`unshare --user --map-root-user --net --mount --pid --fork true`
must succeed).

```bash
make install                      # uv sync --frozen --all-extras (exact versions from uv.lock) + npm ci
export RCP_DATABASE_URL=postgresql+psycopg://rcp:<password>@localhost:5432/rcp
make db                           # alembic upgrade head
printf '%s\n' "<12+ char password>" | rcp users create admin --role admin --password-stdin
make models                       # ~11 min on 2 CPU cores; or `make models-quick` (~30 s)
make dashboard                    # build the React app into dashboard/dist
make worker &                     # background worker (durable job queue)
make serve                        # http://localhost:8000, sign in with the account above
```

Without `uv`: `make install-pip` installs the same pinned versions from `requirements/platform-dev.txt` with
`--require-hashes`.

**Reproducibility.** `uv.lock` pins every direct and transitive Python dependency with hashes;
`requirements/*.txt` are hashed exports (CI fails if they drift from the lock); `package-lock.json` pins the
dashboard. `make lock` re-resolves and re-exports everything.

**Torch wheel note.** The lock resolves `torch` from PyPI, which on Linux is the CUDA build (≈2–3 GB including
`nvidia-*` and `cuda-toolkit` wheels). A CPU-only lock needs the PyTorch CPU index
(`[[tool.uv.index]] url = "https://download.pytorch.org/whl/cpu"`), which the environment that produced this lock
could not reach. Re-lock with that index where it is reachable to shrink images by several GB.

## 2. Model artifacts

Trained models are **build outputs, not source**: they are not committed. Each artifact `X` gets `X.meta.json`
(SHA-256, training command, git commit, Python/NumPy/scikit-learn/torch versions, feature schema) and the directory a
`MANIFEST.json`.

| Command | Effect |
|---|---|
| `make models` | full suite (3 seeds, ablations) → `ml/experiments/artifacts/` and `ml/experiments/results/summary.json` |
| `make models-quick` | smoke models → `ml/experiments/artifacts/quick/` (used automatically if no full models exist) |
| `rcp models verify` | checksum + compatibility report; exit 1 on any problem |

Loading rules: no metadata or checksum mismatch → `ModelIntegrityError`; a scikit-learn pickle from another
**minor** version or a torch model from another **major** version → `ModelCompatibilityError` with the retrain
command. Nothing is loaded silently. Training is seeded; re-running `make models` with the locked dependencies
reproduced the previously published localization numbers exactly (2026-12-10).

**Migration from the old committed pickles** (scikit-learn 1.9.1): they have no metadata and are refused; run
`make models`. Missing models are not an error: detection falls back to uncalibrated thresholds and the heuristic
rankers, with a warning.

## 3. Docker Compose

```bash
cp .env.example .env     # set POSTGRES_PASSWORD and GRAFANA_ADMIN_PASSWORD (no defaults exist)
docker compose up --build -d
docker compose exec api sh -c 'printf "%s\n" "$PW" | python -m rcp.cli users create admin --role admin --password-stdin'
```

Services: `postgres`, `migrate` (one-shot `alembic upgrade head`), `api` (dashboard + REST), `worker`
(investigations, verification, partition maintenance), the five shop services, OpenTelemetry Collector, Prometheus
and Grafana (both bound to localhost). Privilege model: see [SECURITY.md](SECURITY.md#8-containers).

**Status: written and validated with `docker compose config`, but not run in the build environment** (Docker Hub
pulls are blocked there). The CI `container` job builds the image and asserts the non-root, read-only, no-capability
runtime and the rootless sandbox under the worker's seccomp profile.

Scale workers with `docker compose up --scale worker=3`. To use an LLM provider, give the worker an egress route
(attach an egress network or an allow-listing proxy) and set `RCP_LLM_PROVIDER` and the key.

## 4. Configuration

All settings are environment variables with the `RCP_` prefix (`rcp/config.py`, `.env.example`).

| Variable | Default | Meaning |
|---|---|---|
| `RCP_DATABASE_URL` | `postgresql+psycopg://rcp@localhost:5432/rcp` (no password) | SQLAlchemy URL |
| `RCP_LOCALIZATION_MODEL` | `mlp` | primary learned ranker: `mlp`, `graphsage`, `gat` ([why](ML_MODEL_COMPARISON.md)) |
| `RCP_LLM_PROVIDER` / `RCP_LLM_MODEL` | `offline` / `claude-sonnet-5-5` | investigation provider |
| `RCP_ANTHROPIC_API_KEY` / `RCP_OPENAI_API_KEY` | – | worker only |
| `RCP_AUTH_TOKEN_TTL_MINUTES` | 480 | session/token lifetime |
| `RCP_AUTH_COOKIE_SECURE` | `true` | Secure cookie flag (browsers accept it on http://localhost) |
| `RCP_WORKER_LEASE_SECONDS` | 120 | job lease; heartbeats every lease/3 |
| `RCP_JOB_MAX_ATTEMPTS` | 3 | retries before a job is `failed` |
| `RCP_EMBEDDED_WORKER` | `false` | dev only: run a worker thread inside the API |
| `RCP_TELEMETRY_RETENTION_DAYS` / `RCP_PARTITION_DAYS_AHEAD` | 30 / 3 | daily partitions of logs/spans |
| `RCP_SANDBOX_BACKEND` | `auto` | `auto`, `docker`, `namespace` |
| `RCP_SANDBOX_PYTHON` | the platform's interpreter | interpreter used for tests in the sandbox (validated) |
| `RCP_SANDBOX_REQUIRED_MODULES` | pytest, fastapi, httpx, anyio, psutil, prometheus_client, opentelemetry.sdk | checked inside the sandbox before every verification |
| `RCP_SANDBOX_ROOT` | `/var/tmp/rcp-sandbox` | must be owned by the worker user |
| `RCP_SANDBOX_EXTRA_HIDDEN_DIRS` | `[]` | extra directories masked inside the sandbox |
| `RCP_SANDBOX_ALLOW_WEAK_ISOLATION` | `false` | allow an *unisolated* fallback (never automatic) |
| `RCP_SANDBOX_TIMEOUT_SECONDS` / `_MEMORY_MB` / `_CPU_SECONDS` | 180 / 1536 / 240 | sandbox limits |

## 5. Operations

| Task | Command |
|---|---|
| Create / list users, revoke tokens | `rcp users create|list|revoke-tokens` |
| Verify the audit chain | `rcp audit verify` (exit 1 if tampered) |
| Partition status / maintenance | `rcp partitions status`, `rcp partitions maintain` (the worker also runs it hourly) |
| Queue inspection | `GET /api/jobs?status=failed`, `/metrics` → `rcp_jobs{status=...}` |
| Model check | `rcp models verify` |

**Monitoring.** API `/metrics`: `rcp_api_requests_total`, `rcp_api_request_seconds`, `rcp_investigations_total`,
`rcp_jobs{status}`, `rcp_partition_bytes`, `rcp_partition_rows_estimate`. Shop services expose request counters,
latency histograms and process CPU/RSS. Logs are JSON on stderr.

**Upgrades.** `alembic upgrade head` before starting new API/worker versions. Migration `6ccd41f8ade8` marks
investigations left `queued`/`running` by the old in-process executor as failed (they could never finish).
Migration `b3f1c2d4e5a6` rewrites `logs`/`spans` into partitioned tables in one transaction; on large databases
schedule downtime or use an online approach (see [DATABASE_DESIGN.md](DATABASE_DESIGN.md)).

## 6. CI/CD

See `.github/workflows/ci.yml` and [SECURITY.md](SECURITY.md#9-supply-chain). Jobs: `python-quality` (lock check,
format, lint, types) → `python-tests` (PostgreSQL service; migrations round-trip; shopapp tests; platform tests with
coverage on PostgreSQL; ML smoke + `rcp models verify`; live e2e) · `dashboard` (tsc, vitest + coverage, build) ·
`security` (pip-audit, npm audit, bandit, gitleaks, licenses, hadolint) · `codeql` → `container` (build, runtime
assertions, Trivy, SBOM) → `publish` (version tags only: GHCR push with provenance + SBOM, cosign keyless signing
and verification). Publishing has **not** been executed: it requires pushing a tag to GitHub.
