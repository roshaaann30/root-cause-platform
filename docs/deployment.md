# Deployment and operations

## Local (what the build environment ran)

Requirements: Linux, Python ≥ 3.12, Node 22, PostgreSQL 16, git. The namespace sandbox needs root or
unprivileged user namespaces (`unshare --net --mount --pid` must succeed).

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu   # CPU wheel
make install                      # pip install -e ".[ml,dev]" + npm ci
createdb rcp && make db           # alembic upgrade head (or: rcp init-db for a dev database)
make experiments                  # ~12 min on 2 CPU cores: dataset, models, thresholds, docs/results.md
make dashboard                    # build the React app into dashboard/dist
make demo                         # Definition-of-Done run (~2 min)
make serve                        # http://localhost:8000
```

`make experiments-quick` trains small models in ~30 s if you only want to try the demo; the platform falls back to
`ml/experiments/artifacts/quick/` when full artifacts are missing.

## Docker Compose

```bash
cp .env.example .env
make up            # docker compose up --build -d
```

Starts PostgreSQL, the API (+ dashboard + agent worker), the five shop services exporting OTLP to the OpenTelemetry
Collector, Prometheus (scraping every service and the API) and Grafana (provisioned "Shopapp services" dashboard).
The API container gets `SYS_ADMIN` so the namespace sandbox can create namespaces; alternatively build the sandbox
image (`make sandbox-image`) and mount the Docker socket to use the Docker backend. *These files were written for
this project but could not be executed in the build environment (no registry access); treat them as a starting
point.*

## Configuration

All settings are environment variables with the `RCP_` prefix (see `.env.example` and `rcp/config.py`).

| Variable | Default | Meaning |
|---|---|---|
| `RCP_DATABASE_URL` | `postgresql+psycopg://rcp:rcp@localhost:5432/rcp` | SQLAlchemy URL |
| `RCP_LLM_PROVIDER` | `offline` | `offline`, `anthropic` or `openai` |
| `RCP_LLM_MODEL` | `claude-sonnet-5-5` | model id for the chosen provider |
| `RCP_ANTHROPIC_API_KEY` / `RCP_OPENAI_API_KEY` | – | only needed for that provider |
| `RCP_SANDBOX_BACKEND` | `auto` | `auto` (Docker image if present, else namespaces), `docker`, `namespace` |
| `RCP_SANDBOX_ALLOW_WEAK_ISOLATION` | `false` | allow a resource-limited but *unisolated* fallback |
| `RCP_SANDBOX_TIMEOUT_SECONDS` / `_MEMORY_MB` / `_CPU_SECONDS` | 180 / 1536 / 240 | sandbox limits |
| `RCP_AGENT_MAX_TOOL_CALLS` / `RCP_AGENT_MAX_PATCH_ITERATIONS` | 24 / 3 | agent budgets |

## CI (`.github/workflows/ci.yml`)

ruff, mypy, Alembic upgrade + `alembic check` (migrations match models), shopapp tests, platform unit +
integration tests (as root, for the namespace sandbox), the quick ML experiment, the live end-to-end test, and the
dashboard production build.

## Monitoring

* Shop services: `/metrics` (request counter by route/status, latency histogram, process CPU/RSS).
* Platform API: `/metrics` (`rcp_api_requests_total`, `rcp_api_request_seconds`, `rcp_investigations_total`).
* Logs: JSON to stderr (`rcp/logging.py`); shop services write correlated JSON logs to the telemetry directory.
