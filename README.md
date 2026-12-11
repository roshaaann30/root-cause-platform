# Software Failure Intelligence

Root-cause analysis and **verified, safe** fixes for microservice incidents.

When a distributed system fails, most of an incident is spent finding *which* service caused it, because errors
spread from the faulty service to everything that calls it. Then someone reverts the last deploy, which is not
always safe: a deploy can contain a security fix and a bug in the same commit. This project detects the
incident, ranks the services by probability of being the origin, gathers evidence (logs, traces, commits),
proposes a fix, and accepts it only if a verifier that the patch cannot tamper with confirms that the fault is
gone and that required behaviour, including security controls, is still there. A human approves; production is
never touched.

```mermaid
flowchart LR
  APP[5 instrumented services<br/>OpenTelemetry] --> ING[Ingestion] --> PG[(PostgreSQL)]
  INJ[Fault injection<br/>runtime + real bad commits] --> APP
  PG --> DET[Detection<br/>watermark, incremental] --> LOC[Localization<br/>MLP ranker + heuristics]
  LOC --> AG[Investigation<br/>evidence-grounded agent]
  AG --> FIX[Fix: revert or forward fix<br/>+ synthesized regression test]
  FIX --> VER
  subgraph VER[Verification]
    direction TB
    SB[Sandbox, read-only tree:<br/>tests + static analysis] --> OR[Trusted oracle outside the sandbox:<br/>behaviour + security controls]
  end
  VER --> UI[Dashboard: authenticated approval] --> OUT[Outbox job → staging branch<br/>+ hash-chained audit log]
```

## Results

Every number is measured; where nothing was measured, the table says so. Sources are linked.

| | Simulator | Public data (RCAEval) | Live system (5 services, injected faults) |
|---|---|---|---|
| Root cause, top-1 | MLP 97.1 ± 0.5 % (320 held-out incidents, 40 unseen topologies); best non-learned 84.7 % | **not measured**: adapter ready, data host unreachable from the build environment ([why](docs/EXTERNAL_VALIDITY.md)) | 96.5 % (95 % CI 91–99 %) on 114 incidents, rule-based investigator ([report](docs/AGENT_EVALUATION.md)) |
| Detection | precision 0.85, recall 0.88 | not measured | 110/114 incidents detected, 0 false incidents |
| Remediation of code faults | n/a | n/a | **forward fix correct 20/20** (CI 84–100 %); full revert 16/20; SEC-88 revert rejected 4/4 ([report](docs/REMEDIATION.md)) |
| Unsafe actions | n/a | n/a | 0/20 verified remediations remove a control (before this work: 4/114, all SEC-88 reverts) |
| LLM agent | n/a | n/a | **not measured** (needs an API key; harness and comparison report ready) |

Load (2 vCPU, all on one machine, [details](docs/LOAD_TESTING.md)): at 200 services the API sustains 30 req/s at
p95 42 ms with 0 errors; `detect()` 0.91 s.

Read these with their limits: the rule-based investigator, the fault scenarios, the oracles and the repair
operators were all written by the same author, so the live numbers show that the pipeline is sound end to end, not
that it generalises. That is what the public-data column is for, and it is empty.

## How to run

Requirements: Linux, Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22, PostgreSQL 16, Git.

```bash
make install                                    # exact locked dependencies
export RCP_DATABASE_URL=postgresql+psycopg://rcp:<password>@localhost:5432/rcp
createdb rcp && make db
printf '%s\n' "<12+ character password>" | python -m rcp.cli users create admin --role admin --password-stdin
make models                                     # train the rankers (~11 min CPU; models-quick: ~30 s)
make dashboard && make demo                     # inject a bad deploy and follow it to a verified fix
make worker & make serve                        # http://localhost:8000
```

Docker: `cp .env.example .env`, set the passwords, `docker compose up --build`; `scripts/smoke_compose.sh` runs one
incident end to end against the stack (also a CI job).

Tests: `make test` (152 platform tests on PostgreSQL + 74 application tests), `make test-dashboard` (23),
`make test-e2e`. Evaluations: `python -m evaluation.run_agent_eval`, `evaluation.remediation_compare`,
`evaluation.run_external_eval`, `loadtest.run_load`.

## Limitations

* Learned-model accuracy is measured on a purpose-built simulator; the live system has 5 services. External
  validity is untested (see above).
* Only the rule-based investigator has been evaluated. LLM providers are implemented, not measured.
* The repository's own test suite runs inside the code under test and can be forged by a malicious patch; only
  the out-of-process oracle cannot. Behaviour without an oracle check is protected only by forgeable evidence
  ([threat model](docs/SANDBOX_DESIGN.md)).
* The forward-fix search knows five kinds of one-line edit; anything else falls back to a safe revert or a human.
* The compose stack and the CI smoke job were not run in the build environment (no registry access).

## Documentation

[Sandbox design & threat model](docs/SANDBOX_DESIGN.md) ·
[Remediation](docs/REMEDIATION.md) ·
[Interview guide: ten design decisions](docs/INTERVIEW_GUIDE.md) ·
[Engineering notes](docs/ENGINEERING_NOTES.md) ·
[Architecture](docs/ARCHITECTURE.md) ·
[Security](docs/SECURITY.md) ·
[Database](docs/DATABASE_DESIGN.md) ·
[Agent evaluation](docs/AGENT_EVALUATION.md) ·
[ML comparison](docs/ML_MODEL_COMPARISON.md) ·
[External validity](docs/EXTERNAL_VALIDITY.md) ·
[Load testing](docs/LOAD_TESTING.md) ·
[Deployment](docs/DEPLOYMENT.md) ·
[Results (simulator)](docs/results.md)

Author: **Roshan**, B.Tech ECE, SRM Institute of Science and Technology · [GitHub](https://github.com/roshaaann30) · MIT
