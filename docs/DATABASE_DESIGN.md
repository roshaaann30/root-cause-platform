# Database design

PostgreSQL 16 is the system of record: evidence, the investigation lifecycle, the job queue, accounts and the
audit log. Schema changes go only through Alembic (`alembic/versions/`, 6 revisions). CI applies them to an empty
database, runs `alembic check` (no drift between models and migrations), downgrades to base and upgrades again.

## Tables

| Group | Tables | Notes |
|---|---|---|
| Evidence | `services`, `dependencies`, `spans`*, `logs`*, `service_windows`, `commits`, `deployments` | append-only; * = partitioned by day |
| Detection | `anomalies`, `incidents`, `localization_results` | |
| Lifecycle | `investigations`, `investigation_steps`, `patches`, `verification_runs`, `approvals` | `approvals` append-only (trigger) |
| Work | `jobs` | durable queue |
| Security | `users`, `api_tokens`, `audit_events` | tokens stored as SHA-256; `audit_events` append-only + hash chain |
| Ground truth | `fault_injections` | never read by agent tools |

## Job queue (`jobs`)

Columns: `kind`, `payload`, `status ∈ {queued, running, retrying, completed, failed, cancelled}` (CHECK),
`attempts`/`max_attempts`, `run_after`, `lease_owner`, `lease_expires_at`, `idempotency_key`,
`error_history` (last 20 failures), `result`, timestamps, `requested_by_user_id`.

| Concern | Mechanism |
|---|---|
| Exclusive claim | `SELECT id ... WHERE status IN ('queued','retrying') AND run_after <= now() ORDER BY priority DESC, run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED`, then a guarded `UPDATE ... WHERE status IN (...)` (the guard alone gives compare-and-set semantics on SQLite) |
| Index | `ix_jobs_claim (status, run_after, priority)` |
| Crash recovery | lease + heartbeat (every lease/3); `reap_expired` moves `running` jobs with an expired lease to `retrying` (or `failed`) |
| Fencing | `heartbeat`/`complete`/`fail` are `UPDATE ... WHERE lease_owner = :me AND status = 'running'`; a worker that lost its lease cannot overwrite its successor's result |
| Retries | full-jitter exponential backoff, `[ceil/2, ceil]` with `ceil = min(300 s, 2 s × 2^(attempt-1))` |
| Idempotency | partial unique index `uq_jobs_active_idempotency ON jobs(idempotency_key) WHERE status IN ('queued','running','retrying')`; `enqueue` inserts inside a SAVEPOINT and returns the existing active job on conflict |
| Transactional enqueue | the API inserts the investigation row, the job and the audit event in one transaction |

Delivery is at-least-once; handlers are idempotent (see `services/worker.py`). Tested on PostgreSQL: 8 threads
claiming 60 jobs (each claimed exactly once), 6 concurrent duplicate submissions (one job), a worker process
killed with SIGKILL mid-job and recovered by another process, lease fencing, backoff, permanent failure.

## Partitioning of `logs` and `spans`

Why these two: they are by far the largest tables (hundreds of rows per service-minute), append-only, written in
bulk, read by time window (incident ± minutes), and need retention. Everything else is small or relational;
partitioning it would add operational cost for no benefit.

| Decision | Choice |
|---|---|
| Method | `PARTITION BY RANGE (ts)` / `RANGE (start_time)`, one partition per **UTC** day: `logs_p20261210` covers `[2026-12-10 00:00Z, 2026-12-11 00:00Z)` |
| Primary keys | must contain the partition key: `logs (id, ts)`, `spans (span_id, start_time)`. The ORM still maps `id` / `span_id` as identity (sequence-generated / 64-bit random) |
| De-duplication | spans re-ingested from the same file conflict on `(span_id, start_time)` → `ON CONFLICT DO NOTHING` |
| Indexes | declared on the parent (`(service, ts)`, `(trace_id)` etc.) and propagated to every partition |
| Out-of-range rows | a `DEFAULT` partition catches them so inserts never fail; when a day partition is later created for a range that already has rows in the default partition, those rows are moved inside the same transaction and the new table is attached (PostgreSQL validates the default no longer overlaps) |
| Creation | ingestion calls `ensure_partitions(min_day, max_day)` for each batch; the worker's hourly maintenance creates `days_ahead` future days |
| Retention | `drop_expired(retain_days)` detaches and drops whole partitions (instant, no `VACUUM` debt) and deletes expired rows from the default partition; `RCP_TELEMETRY_RETENTION_DAYS` (30) |
| Concurrency | DDL is serialized per table with `pg_advisory_xact_lock` |
| Monitoring | `rcp partitions status`; `/metrics` exports `rcp_partition_bytes` and `rcp_partition_rows_estimate` per partition |
| Migration | `b3f1c2d4e5a6` renames the old tables, creates the partitioned parents, partitions for every existing day plus −1…+3 days, copies rows, transfers sequence ownership, drops the old tables, all in one transaction. Reversible (downgrade tested). For very large existing tables an online migration (attach the old table as a partition, backfill in batches) would be preferable |
| Drift checks | `alembic/env.py` excludes runtime partitions from autogenerate/`alembic check` |

Tested on PostgreSQL: microsecond-before/at/after-midnight routing, a timestamp in a non-UTC session zone,
default-partition rescue (moved, not copied; idempotent), retention, partition pruning (`EXPLAIN` of an incident
time-window query scans exactly one partition), span de-duplication, and the full live pipeline (e2e test).

## Audit and approval immutability

`rcp_reject_modification()` trigger function: `BEFORE UPDATE OR DELETE` (row) and `BEFORE TRUNCATE` (statement) on
`audit_events` and `approvals`. The only exception is `DELETE` on `approvals` when the transaction set
`rcp.allow_purge = 'on'`, which only `wipe_evidence` does and which it records in the audit chain. See
[SECURITY.md](SECURITY.md#5-audit-log--implemented--tested).

## Testing strategy

* `RCP_TEST_DATABASE_URL` → each pytest session creates `rcp_test_<random>`, applies the **real migrations**, and
  drops it afterwards (`WITH (FORCE)`). CI sets `RCP_REQUIRE_POSTGRES=1`, which makes a missing PostgreSQL a hard
  error instead of a skip.
* Without it, tests fall back to SQLite (`create_all`) for fast local runs; PostgreSQL-only tests are reported as
  skipped with an explicit reason (10 tests at the time of writing).
* Each test starts from `wipe_evidence` (accounts and the audit log are preserved, as in production).
