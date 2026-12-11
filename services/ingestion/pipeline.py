"""Ingestion pipeline: telemetry directory + git repo -> normalized evidence in the database."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from rcp.logging import get_logger
from rcp.models import (
    Commit,
    Dependency,
    Deployment,
    FaultInjection,
    LogRecord,
    Service,
    ServiceWindow,
    Span,
)
from services.ingestion.aggregate import dependencies_from_spans, windows_from_spans
from services.ingestion.git_ingest import known_services_from_config, read_commits
from services.ingestion.parsers import (
    iter_jsonl,
    parse_span,
    parse_structured_log,
    parse_unstructured_file,
)

log = get_logger(__name__)
CHUNK = 2000


@dataclass
class IngestReport:
    spans: int = 0
    logs: int = 0
    windows: int = 0
    commits: int = 0
    deployments: int = 0
    dependencies: int = 0
    label_id: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _insert_ignore(session: Session, model: type, rows: list[dict[str, Any]], keys: list[str]) -> None:
    if not rows:
        return
    dialect = session.get_bind().dialect.name
    for i in range(0, len(rows), CHUNK):
        chunk = rows[i : i + CHUNK]
        stmt: Any
        if dialect == "postgresql":
            stmt = pg_insert(model).values(chunk).on_conflict_do_nothing(index_elements=keys)
        else:
            stmt = sqlite_insert(model).values(chunk).on_conflict_do_nothing(index_elements=keys)
        session.execute(stmt)


def _ensure_partitions_for(
    session: Session, stamps: list[datetime], tables: tuple[str, ...] = ("spans",)
) -> None:
    """Create the daily partitions this batch needs before inserting (no-op on SQLite)."""
    from datetime import UTC

    from rcp.partitions import ensure_partitions

    if stamps:
        days = [(s if s.tzinfo else s.replace(tzinfo=UTC)).astimezone(UTC).date() for s in stamps]
        ensure_partitions(session, min(days), max(days), tables)


def _relativize(text: str | None, repo: Path) -> str | None:
    if not text:
        return text
    return text.replace(str(repo.resolve()) + "/", "")


def ingest_run(session: Session, telemetry_dir: Path, repo: Path, window_seconds: int) -> IngestReport:
    report = IngestReport()
    known = known_services_from_config(repo)
    cfg = json.loads((repo / "config" / "services.json").read_text())
    databases = set(cfg.get("databases", {}))

    # --- services ---------------------------------------------------------------------------
    existing = {s.name for s in session.scalars(select(Service))}
    for name, spec in cfg["services"].items():
        if name not in existing:
            session.add(Service(name=name, kind=spec.get("kind", "service"), source_path=f"shopapp/{name}"))
    for name in databases - existing:
        session.add(Service(name=name, kind="database", source_path=None))
    session.flush()

    # --- spans ------------------------------------------------------------------------------
    span_rows: list[dict[str, Any]] = []
    parent_of: dict[str, str | None] = {}
    from services.ingestion.otlp import iter_otlp_file

    # native exporter files (*.spans.jsonl) and OTel Collector file-exporter output (*.otlp.jsonl, any
    # OTel-instrumented app); a span seen in both is de-duplicated on insert
    sources = [iter_jsonl(p) for p in sorted(telemetry_dir.glob("*.spans.jsonl"))]
    sources += [iter_otlp_file(p) for p in sorted(telemetry_dir.glob("*.otlp.jsonl"))]
    seen_ids: set[str] = set()
    for source in sources:
        for raw in source:
            parent_of[raw["span_id"]] = raw.get("parent_span_id")
            row = parse_span(raw)
            if row and row["span_id"] not in seen_ids:
                seen_ids.add(row["span_id"])
                span_rows.append(row)
    # services that only appear in telemetry (external apps without a services.json entry)
    for name in sorted({r["service"] for r in span_rows} - existing - set(cfg["services"]) - databases):
        session.add(Service(name=name, kind="service", source_path=None))
        existing.add(name)
    session.flush()
    # INTERNAL spans (framework internals) are not persisted: re-parent their children onto the
    # nearest persisted ancestor so trace trees stay connected.
    kept = {r["span_id"] for r in span_rows}
    for r in span_rows:
        parent, hops = r["parent_span_id"], 0
        while parent is not None and parent not in kept and parent in parent_of and hops < 32:
            parent, hops = parent_of[parent], hops + 1
        r["parent_span_id"] = parent
    _ensure_partitions_for(session, [r["start_time"] for r in span_rows])
    # on PostgreSQL the partitioned table's unique key must include the partition column
    span_key = ["span_id", "start_time"] if session.get_bind().dialect.name == "postgresql" else ["span_id"]
    _insert_ignore(session, Span, span_rows, span_key)
    report.spans = len(span_rows)

    # --- logs (structured JSON + unstructured stdout) ---------------------------------------
    log_rows: list[dict[str, Any]] = []
    for path in sorted(telemetry_dir.glob("*.log.jsonl")):
        service = path.name.split(".")[0]
        for raw in iter_jsonl(path):
            row = parse_structured_log(raw, service)
            row["exception"] = _relativize(row["exception"], repo)
            log_rows.append(row)
    for path in sorted(telemetry_dir.glob("*.stdout.log")):
        for row in parse_unstructured_file(path, path.name.split(".")[0]):
            row["exception"] = _relativize(row["exception"], repo)
            log_rows.append(row)
    _ensure_partitions_for(session, [r["ts"] for r in log_rows], tables=("logs",))
    for i in range(0, len(log_rows), CHUNK):
        session.execute(insert(LogRecord), log_rows[i : i + CHUNK])
    report.logs = len(log_rows)

    # --- deployments ------------------------------------------------------------------------
    deploys: list[tuple[str, datetime]] = []
    dep_path = telemetry_dir / "deployments.jsonl"
    if dep_path.exists():
        for raw in iter_jsonl(dep_path):
            when = datetime.fromisoformat(raw["ts"])
            session.add(Deployment(service=raw["service"], commit_hash=raw["commit"], deployed_at=when))
            report.deployments += 1
            if not raw.get("initial"):
                deploys.append((raw["service"], when))

    # --- windows ----------------------------------------------------------------------------
    span_df = pd.DataFrame(span_rows)
    proc_rows = [r for p in telemetry_dir.glob("*.proc.jsonl") for r in iter_jsonl(p)]
    windows = windows_from_spans(span_df, pd.DataFrame(proc_rows), deploys, databases, window_seconds)
    win_rows = []
    for rec in windows.to_dict("records"):
        rec["window_start"] = rec["window_start"].to_pydatetime()
        rec["window_seconds"] = window_seconds
        rec["deploy_event"] = bool(rec["deploy_event"])
        for k in ("cpu_percent", "memory_mb"):
            rec[k] = None if pd.isna(rec[k]) else float(rec[k])
        win_rows.append(rec)
    _insert_ignore(session, ServiceWindow, win_rows, ["service", "window_start"])
    report.windows = len(win_rows)

    # --- dependencies -----------------------------------------------------------------------
    if not span_df.empty:
        now = datetime.now(UTC)
        for rec in dependencies_from_spans(span_df).to_dict("records"):
            dep = session.scalar(
                select(Dependency).where(
                    Dependency.source == rec["source"], Dependency.target == rec["target"]
                )
            )
            if dep is None:
                session.add(
                    Dependency(
                        source=rec["source"],
                        target=rec["target"],
                        call_count=int(rec["call_count"]),
                        first_seen=now,
                        last_seen=now,
                    )
                )
            else:
                dep.call_count += int(rec["call_count"])
                dep.last_seen = now
            report.dependencies += 1

    # --- git ---------------------------------------------------------------------------------
    commits = read_commits(repo, known)
    _insert_ignore(session, Commit, commits, ["hash"])
    report.commits = len(commits)

    # --- ground truth (evaluation only) -----------------------------------------------------
    gt_path = telemetry_dir / "ground_truth.json"
    if gt_path.exists():
        gt = json.loads(gt_path.read_text())
        label = FaultInjection(
            scenario=gt["scenario"],
            fault_type=gt["fault_type"],
            target_service=gt["root_cause"],
            started_at=datetime.fromisoformat(gt["started_at"]),
            ended_at=datetime.fromisoformat(gt["ended_at"]) if gt.get("ended_at") else None,
            params={**gt.get("params", {}), "run_id": gt["run_id"], "load": gt.get("load", {})},
            commit_hash=gt.get("commit_hash"),
        )
        session.add(label)
        session.flush()
        report.label_id = label.id
    session.flush()
    log.info("ingestion complete", extra=report.as_dict())
    return report


# Never purged: accounts, credentials and the audit trail outlive any demo reset.
PRESERVED_TABLES = frozenset({"users", "api_tokens", "audit_events", "login_throttle"})


def wipe_evidence(session: Session, actor: str = "system") -> None:
    """Remove all telemetry, incidents and investigation artifacts (demo reset). Accounts and the audit
    log are kept, and the purge itself is recorded in the audit log."""
    from sqlalchemy import text

    from rcp.db import Base
    from rcp.security import audit

    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SET LOCAL rcp.allow_purge = 'on'"))  # see migration 82ba7bf04487
    purged = []
    for table in reversed(Base.metadata.sorted_tables):
        if table.name not in PRESERVED_TABLES:
            session.execute(delete(table))
            purged.append(table.name)
    audit(session, None, "evidence.purged", None, None, {"tables": purged, "by": actor})
