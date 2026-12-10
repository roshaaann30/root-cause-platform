# Public microservice benchmarks (Online Boutique, Train-Ticket)

**Status: Blocked in the build environment. Integration pieces implemented and unit-tested; no benchmark
results exist.** No number in this repository comes from Online Boutique or Train-Ticket.

## What was required

Deploy Online Boutique and Train-Ticket, verify normal operation, inject controlled faults, collect telemetry,
run investigations, score root cause and remediation, validate the application after remediation, and compare
with the internal simulator and the bundled shopapp under consistent configurations.

## Exact blockers

| Requirement | Blocker observed on 2026-12-10 |
|---|---|
| Container images (Online Boutique images on `us-central1-docker.pkg.dev`/`gcr.io`, Train-Ticket images on Docker Hub, Chaos Mesh images) | Registry access refused by the environment's egress allow-list: `registry-1.docker.io: connect_rejected, HTTP 403` |
| A Kubernetes cluster (both benchmarks ship as k8s manifests/Helm charts; Chaos Mesh is a k8s operator) | None available; creating one (kind/k3d) also needs registry pulls |
| Resources | Build machine: 2 vCPU, 7 GiB RAM. Online Boutique runs 11 services + load generator (upstream recommends ≥ 4 vCPU / 4 GiB for the app alone); Train-Ticket runs ~40 services plus databases and is documented as needing far more memory than 7 GiB |

## Implemented (usable once a cluster is available)

| Piece | Path | Status |
|---|---|---|
| OTLP/JSON ingestion: any OTel-instrumented app's traces (via the Collector `file` exporter) become platform spans; services are discovered from telemetry when no `services.json` exists; peer services derived from `peer.service` / `server.address` / `net.peer.name` / `rpc.service` | `services/ingestion/otlp.py`, `services/ingestion/pipeline.py` | Implemented + unit-tested (`tests/unit/test_otlp_adapter.py`), including gRPC spans shaped like Online Boutique's |
| Collector config writing `*.otlp.jsonl` | `benchmarks/collector-file-export.yaml` | Written, not executed |
| Fault catalog for Online Boutique v0.10.7 (6 faults: payment delay, currency packet loss, recommendation CPU, catalog memory, redis-cart failure, shipping partition), each labelled with its root cause | `benchmarks/online-boutique/faults/faults.yaml` | Written (YAML validated), not executed |
| Fault catalog for Train-Ticket v1.0.0 (4 faults) | `benchmarks/train-ticket/faults/faults.yaml` | Written, not executed |
| Versions pinned against upstream tags | Online Boutique `v0.10.7`, Train-Ticket `v1.0.0`, Chaos Mesh `v2.8.9` (latest tags read with `git ls-remote` on 2026-12-10) | — |

## Runbook (for a machine with a cluster and registry access)

```bash
# 1. cluster + chaos operator
kind create cluster --name rcp-bench
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm install chaos-mesh chaos-mesh/chaos-mesh -n chaos-mesh --create-namespace --version 2.8.9

# 2. Online Boutique with OpenTelemetry enabled
git clone --branch v0.10.7 --depth 1 https://github.com/GoogleCloudPlatform/microservices-demo
kubectl create ns boutique
kubectl apply -n boutique -k microservices-demo/kustomize/components/google-cloud-operations  # or the otel component;
#   point OTEL exporters at a collector deployed with benchmarks/collector-file-export.yaml
kubectl -n boutique wait --for=condition=available deploy --all --timeout=600s

# 3. verify normal operation: loadgenerator running, frontend p95 stable, no 5xx for >= 5 min

# 4. per fault: apply, wait 120 s, remove, ingest, detect, investigate
kubectl apply -f benchmarks/online-boutique/faults/faults.yaml --dry-run=client   # validate
kubectl apply -f <single fault document>
rcp ingest /telemetry && rcp investigate <incident id>
```

Ground truth for scoring is the `rcp.root-cause` label on each chaos object.

## What could not be compared, and why that matters

* **Remediation on the benchmarks is out of scope as designed.** The platform's patch path needs the application's
  source repository and a test suite it can run in the sandbox; the chaos faults above are infrastructure faults,
  for which the correct output is a diagnosis and no patch (the same `no_code_fix` class as most of the internal
  catalog). Code-fault benchmarks would need injected commits into the benchmark's own repositories.
* **Detection thresholds were calibrated on the simulator** and validated on the shopapp; they have not been
  validated on gRPC-heavy traffic. Expect recalibration.
* **Cross-environment comparison** (simulator vs shopapp vs benchmarks) is therefore limited to simulator vs shopapp
  in this repository: see [ML_MODEL_COMPARISON.md](ML_MODEL_COMPARISON.md) and
  [AGENT_EVALUATION.md](AGENT_EVALUATION.md).
