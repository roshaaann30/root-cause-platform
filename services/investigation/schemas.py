"""Structured outputs of the investigation agent."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

FaultCategory = Literal[
    "code_change",
    "configuration_change",
    "resource_exhaustion",
    "dependency_failure",
    "latency_degradation",
    "error_spike",
    "unknown",
]
Remediation = Literal["patch", "config_change", "rollback", "infrastructure", "none"]


class EvidenceItem(BaseModel):
    ref: str = Field(
        description="Evidence reference exactly as returned by a tool, e.g. 'log:42' or 'trace:<id>'"
    )
    observation: str = Field(description="What this evidence shows, in one sentence")


class Alternative(BaseModel):
    service: str
    explanation: str
    why_less_likely: str


class CodeLocation(BaseModel):
    file: str
    line: int | None = None


class RootCauseReport(BaseModel):
    incident_id: int
    suspected_service: str
    fault_category: FaultCategory
    summary: str = Field(description="2-4 sentence root cause statement")
    evidence_chain: list[EvidenceItem]
    trace_ids: list[str] = Field(default_factory=list)
    log_refs: list[str] = Field(default_factory=list, description="'log:<id>' references")
    commit_hashes: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    confidence_label: Literal["low", "medium", "high"]
    alternative_explanations: list[Alternative]
    recommended_next_step: str
    code_location: CodeLocation | None = None
    remediation: Remediation = "none"


class PatchProposal(BaseModel):
    files: list[str]
    unified_diff: str = Field(description="A unified diff (git format) relative to the repository root")
    rationale: str
    evidence_refs: list[str] = Field(default_factory=list)
