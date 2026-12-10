PY ?= python3
.DEFAULT_GOAL := help

help:  ## list targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

install:  ## reproducible install from uv.lock (Python) and package-lock.json (dashboard)
	uv sync --frozen --all-extras
	cd dashboard && npm ci

install-pip:  ## same pinned versions with plain pip (hash-checked)
	$(PY) -m pip install --require-hashes -r requirements/platform-dev.txt
	$(PY) -m pip install --no-deps -e .

lock:  ## re-resolve dependencies (then commit uv.lock and requirements/*.txt)
	uv lock
	uv export --frozen --extra ml --no-emit-project -o requirements/platform.txt
	uv export --frozen --all-extras --no-emit-project -o requirements/platform-dev.txt
	uv pip compile requirements/shopapp.in -p 3.12 --generate-hashes -o requirements/shopapp.txt

db:  ## apply database migrations
	alembic upgrade head

experiments:  ## generate the labelled dataset, train + evaluate all models (~12 min CPU)
	$(PY) -m ml.experiments.run_experiments
	$(PY) -m ml.experiments.error_analysis
	$(PY) scripts/make_results_doc.py

models: experiments  ## alias: train every model into ml/experiments/artifacts

models-quick:  ## train smoke-test models into ml/experiments/artifacts/quick (~1 min)
	$(PY) -m ml.experiments.run_experiments --quick --skip-ablations

experiments-quick:  ## tiny smoke version of the experiment suite (~30 s)
	$(PY) -m ml.experiments.run_experiments --quick

demo:  ## Definition of Done: inject a bad deploy and follow it to a verified fix
	$(PY) scripts/demo.py --scenario payments-bad-deploy

demo-serve:  ## demo, then serve the dashboard on :8000
	$(PY) scripts/demo.py --scenario payments-bad-deploy --serve

live-benchmark:  ## inject every scenario twice into the live services and score the pipeline (~25 min)
	$(PY) scripts/live_benchmark.py --repeats 2
	$(PY) scripts/make_results_doc.py

dashboard:  ## build the dashboard (served by the API from dashboard/dist)
	cd dashboard && npm run build

serve:  ## run the API + dashboard on :8000
	uvicorn services.api.main:app --host 0.0.0.0 --port 8000

dev-dashboard:  ## dashboard dev server with hot reload on :5173 (proxies /api to :8000)
	cd dashboard && npm run dev

worker:  ## run a background worker (investigations, verification, partition maintenance)
	$(PY) -m rcp.cli worker

eval:  ## run the 114-incident agent evaluation against the live services (~105 min)
	$(PY) -m evaluation.run_agent_eval --provider offline --out evaluation/results/offline

loadtest:  ## load test at 10/50/200 services (needs PostgreSQL; ~20 min)
	$(PY) -m loadtest.run_load --services 10 50 200

compare-models:  ## controlled GNN vs MLP comparison (~12 min)
	$(PY) -m ml.experiments.compare_gnn_mlp

test:  ## unit + integration tests (platform and shopapp)
	$(PY) -m pytest tests
	cd microservices && $(PY) -m pytest tests -q

test-e2e:  ## full live end-to-end test (starts services on ports 8101-8105)
	$(PY) -m pytest -m e2e tests/e2e

lint:  ## ruff + mypy + typescript
	ruff format --check .
	ruff check .
	mypy rcp services ml evaluation loadtest
	cd dashboard && npx tsc -b

test-dashboard:  ## dashboard behavioural tests (vitest)
	cd dashboard && npm test

sandbox-image:  ## build the docker image used by the Docker sandbox backend
	docker build -f infrastructure/docker/sandbox.Dockerfile -t rcp-sandbox:latest .

up:  ## full stack with Postgres, Prometheus, Grafana, OTel collector
	docker compose up --build -d

.PHONY: help install worker eval loadtest compare-models test-dashboard install-pip lock models models-quick db experiments experiments-quick demo demo-serve live-benchmark dashboard serve dev-dashboard test test-e2e lint sandbox-image up
