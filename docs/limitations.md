# Limitations and future work

## Scientific limitations

* **The headline localization numbers come from a simulator I designed.** The simulator models real mechanisms
  (timeouts, retries, fallbacks, queueing, partial observability, confounders), but its fault mix decides how hard
  the benchmark is. On plain single-node faults the graph heuristics are within ~1 point of the learned models; the
  learned models win on the confounded variants (amplify, co-located). Real incident corpora would be the next test.
* **Graph structure did not help enough to justify a GNN.** A controlled 5-seed comparison found no significant
  difference between GraphSAGE and a feature-identical MLP, although rewiring the edges does hurt GraphSAGE (so the
  graph carries signal that the per-node features already capture). The MLP is now the default
  ([ML_MODEL_COMPARISON.md](ML_MODEL_COMPARISON.md)).
* **The live system is small.** Six nodes make Top-3 weak evidence and the live benchmark has 16 runs; treat live
  numbers as a sim-to-real sanity check, not as an accuracy estimate.
* **Detection is evaluated with a 30 s detection window** and incident-level matching; window-level recall is low
  by construction (see results). Slow faults (memory leaks) are the main miss.
* **Human fix acceptance was not measured.** The platform records approvals and computes the rate, but no
  reviewer study was run.

## Engineering limitations

* The offline investigator only proposes *revert-style* patches; non-revert fixes need the LLM provider. The LLM
  providers are implemented against the public APIs but were not exercised here (no API key in this environment).
  The agent evaluation shows where revert-only remediation is unsafe ([AGENT_EVALUATION.md](AGENT_EVALUATION.md)).
* Container images, `docker-compose.yml`, Grafana and the OTel Collector were written but not run in the build
  environment (no access to container registries); CI is configured to build and check them. The Linux-namespace
  sandbox (privileged and rootless), PostgreSQL, migrations, queue, API, dashboard and live services were run and
  tested.
* Ingestion is batch (per telemetry directory), not a streaming consumer; detection reruns over all stored
  windows. A Kafka/OTLP streaming path and incremental detection are the natural next step.
* Investigations run on `rcp worker` processes fed by a durable PostgreSQL queue (done in this pass). A single
  PostgreSQL instance is still a single point of failure; HA PostgreSQL is out of scope.
* Frontend tests cover authentication, review and investigation workflows (23 tests); charts and the graph view are
  not tested beyond type-checking.

## Future work

1. Train/evaluate on public RCA datasets (e.g. RCAEval, Nezha, the AIOps challenge data) via an adapter to the
   `service_windows` schema.
2. Multi-root and cascading-failure labels; temporal GNNs over the window sequence instead of a single snapshot.
3. Let the agent request targeted experiments (e.g. replay the failing trace input in the sandbox) as evidence.
4. Regression-test synthesis: turn the failing trace into a new test before patching.
5. A reviewer study to measure fix acceptance and time saved.
