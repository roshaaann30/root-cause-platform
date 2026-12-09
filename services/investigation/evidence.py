"""Evidence ledger and validator: the mechanism that keeps the agent grounded.

Every tool result registers the evidence references it returned (``log:123``,
``trace:<id>``, ``commit:<sha>``, ``metrics:payments``, ``file:path#L10-L20`` ...). A report may
only cite references present in the ledger, and cited trace ids / commit hashes / log ids are
re-checked against the database. A report that cites anything else is rejected and sent back
to the agent with the list of violations.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp.models import Commit, LogRecord, Service, Span
from services.investigation.schemas import RootCauseReport

REF_RE = re.compile(r"^(log|trace|span|commit|metrics|anomaly|deploy|file|localization):(.+)$")


@dataclass
class EvidenceLedger:
    refs: dict[str, str] = field(default_factory=dict)  # ref -> short description

    def add(self, ref: str, description: str = "") -> str:
        if not REF_RE.match(ref):
            raise ValueError(f"malformed evidence ref {ref!r}")
        self.refs.setdefault(ref, description[:200])
        return ref

    def __contains__(self, ref: str) -> bool:
        return ref in self.refs

    def by_kind(self, kind: str) -> list[str]:
        return [r for r in self.refs if r.startswith(kind + ":")]


@dataclass
class ValidationResult:
    ok: bool
    errors: list[str]


def validate_report(report: RootCauseReport, ledger: EvidenceLedger, session: Session,
                    incident_id: int) -> ValidationResult:
    errors: list[str] = []
    if report.incident_id != incident_id:
        errors.append(f"incident_id must be {incident_id}")
    services = set(session.scalars(select(Service.name)))
    if report.suspected_service not in services:
        errors.append(f"suspected_service {report.suspected_service!r} is not a known service")
    if len(report.evidence_chain) < 3:
        errors.append("evidence_chain needs at least 3 items")
    cited = [e.ref for e in report.evidence_chain]
    cited += [f"trace:{t}" for t in report.trace_ids]
    cited += [f"commit:{c}" for c in report.commit_hashes]
    cited += list(report.log_refs)
    for ref in cited:
        if not REF_RE.match(ref):
            errors.append(f"malformed reference {ref!r}")
        elif ref not in ledger:
            errors.append(f"reference {ref!r} was never returned by a tool in this investigation")
    for t in report.trace_ids:
        if session.scalar(select(Span.span_id).where(Span.trace_id == t).limit(1)) is None:
            errors.append(f"trace {t} does not exist")
    for c in report.commit_hashes:
        if session.get(Commit, c) is None:
            errors.append(f"commit {c} does not exist")
    for ref in report.log_refs:
        m = REF_RE.match(ref)
        if m and m.group(1) == "log":
            try:
                if session.get(LogRecord, int(m.group(2))) is None:
                    errors.append(f"log record {ref} does not exist")
            except ValueError:
                errors.append(f"log ref {ref} must be numeric")
    if not report.alternative_explanations:
        errors.append("at least one alternative explanation is required")
    return ValidationResult(ok=not errors, errors=errors)
