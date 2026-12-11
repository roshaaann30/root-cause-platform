# Load testing: 10, 50 and 200 services

All numbers below were measured on 2026-12-10 with `loadtest/run_load.py`; raw data in
`loadtest/results/results.json` and `samples_*.json`. Nothing is extrapolated.

## Environment and method

| Item | Value |
|---|---|
| Machine | one VM, **2 vCPU**, 8.4 GB RAM, Linux 6.18; everything (PostgreSQL, API, workers, load generator) on the same machine |
| Database | PostgreSQL 16.15, local, `logs`/`spans` partitioned by day |
| API | uvicorn, 2 worker processes, authenticated (bearer token) |
| Workers | 3 `rcp worker` processes, lease 6 s |
| Telemetry | synthesized: N-service topology from the simulator, 5 minutes of 5 s metric windows with one injected error-burst fault, 200 spans + 40 logs per service-minute (12 k rows at N=10, 240 k at N=200) |

The demo application has only 5 services, so larger sizes use synthetic telemetry pushed through the **real** code
paths: the ingestion bulk-insert path into partitioned tables, `detect()` (detectors + all localization models), the
durable queue with real worker processes, and the HTTP API.

Phases per size: **ingest**; **detect**; **queue** (24 investigations, 3 workers, one worker `SIGKILL`ed while
running a job); **API** with a mix of `/api/incidents`, `/api/overview`, `/api/graph`, `/api/incidents/{id}`,
`/api/jobs`, `/api/investigations`: *normal* (open loop, 10 req/s, 30 s), *sustained* (open loop, 30 req/s, 90 s),
*burst* (closed loop, 64 concurrent clients, 15 s), *under DB pressure* (10 req/s while 4 threads run full-table
aggregations).

## Results

| | 10 services | 50 services | 200 services (before fix) | **200 services** |
|---|---|---|---|---|
| Ingest rate (spans+logs) | 4,671 rows/s | 3,929 rows/s | — | 4,248 rows/s |
| `detect()` wall time | 0.45 s | 0.83 s | 1.99 s | 2.36 s |
| Queue throughput | 123 /min | 125 /min | — | 125 /min |
| Job latency p50 / p95 / p99 | 1.9 / 2.1 / 9.1 s | 1.9 / 2.0 / 8.9 s | — | 1.9 / 2.1 / 9.0 s |
| Worker utilization | 10 % | 11 % | — | 12 % |
| Killed worker's job recovered after | 9.1 s | 8.9 s | (job finished before the kill) | 9.0 s |
| API normal: rps, p50 / p95 / p99 | 10.0, 9 / 17 / 42 ms | 10.0, 12 / 44 / 107 ms | 10.0, 13 / 234 / 323 ms | 10.0, 13 / 111 / 146 ms |
| API sustained 30 req/s | 30.0, 9 / 17 / 68 ms | 30.0, 12 / 53 / 115 ms | **22.7 achieved, 7.8 s / 37 s / 44 s** | 30.0, 12 / 40 / 112 ms |
| API burst (64 clients) | 146 rps, 394 / 863 / 1172 ms | 86 rps, 647 / 1461 / 1937 ms | 30 rps, 1.9 / 4.2 / 5.2 s | 84 rps, 643 / 1553 / 2153 ms |
| API under DB pressure | 27 / 58 / 237 ms | 36 / 303 / 420 ms | 12 s / 22 s / 25 s | 68 / 225 / 709 ms |
| Error rate (all phases) | 0 | 0 | 0 | 0 |
| System CPU during burst (mean) | 91 % | not recorded¹ | — | 93 % |
| PostgreSQL CPU, sustained / DB pressure | 5 % / 141 % | not recorded¹ | — | 17 % / 94 % |
| API RSS (2 workers) | 350–390 MB | not recorded¹ | — | 366–403 MB |
| DB connections (max) | 32 | not recorded¹ | — | 33 |

¹ A sampler bug (it stopped when the previous size's API process exited) lost the resource samples of the 50-service
round; fixed in `loadtest/run_load.py`. Latency and throughput for that round were measured by the load generator
and are unaffected.

![API latency](images/load_api_latency.png)
![Queue drain](images/load_queue_depth.png)

## What the load test found and fixed

**At 200 services the API saturated below 30 req/s.** `/api/incidents/{id}` returned the metric series of *every*
service in the incident window (200 services × 60 windows ≈ 12,000 ORM rows per request, 218 ms each). It now
returns only the services worth charting (affected, anomalous and top-5 ranked, at most 12), selecting columns rather
than ORM objects: **218 ms → 13.6 ms**. Re-running the 200-service round: sustained load went from 22.7 req/s at
p95 37 s to 30 req/s at p95 40 ms, and DB-pressure p95 from 22 s to 225 ms. The 10/50-service rows were measured
before the fix (it matters little at those sizes).

## Re-run after the correctness/scalability fixes (2026-12-11)

Same script, `--services 200`, same kind of machine (2 vCPU, 8 GB), fresh database for each run. "Before" is commit
`40b06b8` (API unchanged since `2e662d4`); "after" is the commit that split the API into routers. Raw data:
`loadtest/results/results_200_before_phase2.json` and `results_200_after_phase2.json`. **One run each**, so
differences of a few tens of percent in tail latency are within run-to-run noise; only the `detect()` change is
clearly outside it. Neither run had calibrated detector artifacts (`make experiments` was not run), identically.

| 200 services | before | after |
|---|---|---|
| `detect()` wall time | 2.00 s | **0.91 s** |
| API normal 10 req/s, p50 / p95 / p99 | 13 / 43 / 107 ms | 15 / 43 / 124 ms |
| API sustained 30 req/s, p50 / p95 / p99 | 15 / 49 / 134 ms | 15 / 42 / 124 ms |
| API burst (64 clients): throughput, p50 / p95 / p99 | 70 rps, 845 / 1571 / 2115 ms | 80 rps, 669 / 1651 / 2325 ms |
| API under DB pressure, p50 / p95 / p99 | 100 / 343 / 1010 ms | 86 / 294 / 756 ms |
| Errors | 0 | 0 |

What this does and does not show:

* `detect()` halves because localization now reads a bounded window (20 windows of history) instead of every window,
  and the series are loaded as columns, not ORM objects.
* The load test's dataset has **two incidents and a handful of investigations**, so the bounded `/api/overview`,
  keyset pagination and the deployments lower bound cannot show their benefit here: their cost was proportional to
  history the test does not create. They are covered by tests that count the rows materialised
  (`tests/integration/test_bounded_queries.py`), not by this benchmark. A load test with months of history would be
  needed to measure them; it was not run.
* Burst p95/p99 moved in opposite directions to throughput and p50; with one run each I do not read anything into it.

## Interpretation and limits

* **Capacity on this machine:** ≈ 85 req/s closed-loop at 50–200 services (146 at 10), CPU-bound (system CPU
  91–93 % in bursts); latency then grows through queueing, with no errors. Sustained 30 req/s is comfortable.
* **Ingestion** runs at ~4 k rows/s single-threaded through `INSERT ... ON CONFLICT` into partitioned tables, flat
  from 12 k to 240 k rows; the 200-service seed took ~57 s.
* **Detection** grows sub-linearly with the number of services (0.45 s → 2.4 s for 20× more services).
* **Queue:** throughput is flat across sizes because the synthetic investigations are cheap (no patches); utilization
  of 10–12 % shows the queue is not the bottleneck. Job p99 ≈ 9 s is the killed job, recovered after its 6 s lease
  expired plus the reaper interval, on its second attempt, by a replacement worker. **No investigation was lost.**
  Real investigations with sandbox verification take 30–70 s each (see AGENT_EVALUATION.md), so a real deployment needs
  roughly one worker per concurrent verification.
* **DB pressure:** concurrent full-table scans raise API p95 into the hundreds of milliseconds at 200 services; the
  API stays correct. Read replicas or limiting ad-hoc analytics would isolate them in production.
* Single-machine test: the load generator competes with the system under test for the same 2 vCPUs, so these are
  lower bounds on capacity. No horizontal-scaling test was run.
