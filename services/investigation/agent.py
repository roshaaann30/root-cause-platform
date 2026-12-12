"""Investigation workflow (a small state machine, see ``workflow.py``).

    bootstrap -> agent <-> tools -> validate --(invalid, retries left)--> agent
                                       |
                                       +--(valid)--> plan_fix --(code/config fix)--> propose_patch -> verify
                                                         |                              ^            |
                                                         +--(no code fix)--> finalize   +--(failed)--+--> finalize

Persisted artifacts: Investigation (report, status), InvestigationStep (live timeline),
Patch + VerificationRun (every candidate, accepted or rejected).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from pydantic import ValidationError
from sqlalchemy.orm import Session

from rcp.config import Settings, get_settings
from rcp.db import SessionLocal
from rcp.logging import get_logger
from rcp.models import Incident, Investigation, InvestigationStep, Patch, VerificationRun
from services.investigation.evidence import EvidenceLedger, validate_report
from services.investigation.offline import OfflineInvestigator, OfflinePatcher
from services.investigation.providers import AnthropicProvider, LLMProvider, OpenAIProvider
from services.investigation.schemas import PatchProposal, RootCauseReport
from services.investigation.tools import TOOL_SPECS, InvestigationTools
from services.investigation.workflow import END, Workflow
from services.verification.sandbox import SandboxUnavailable, select_backend
from services.verification.verifier import apply_patch, policy_violations, snapshot, verify

log = get_logger(__name__)

SYSTEM_PROMPT = """You are an SRE investigation agent performing root cause analysis for incident {incident_id}.
Rules:
- Use ONLY the provided tools to gather evidence. Never invent log lines, trace ids, commits, metrics or test results.
- Every claim in your report must cite an evidence reference string exactly as a tool returned it
  (e.g. "log:123", "trace:<id>", "commit:<sha>", "metrics:<service>", "localization:graphsage", "file:path#L1-L9").
- Distinguish the origin of a failure from services that merely propagate it (callers of a failing dependency).
- Correlate with deployments and commits when available; inspect diffs and source before blaming code.
- Give calibrated confidence and at least one alternative explanation.
When you have enough evidence, call submit_report with the structured report."""

PATCH_PROMPT = """You are fixing incident {incident_id}. Root cause report:
{report}
Write a minimal unified diff (git format, paths relative to repo root, a/ and b/ prefixes) that fixes the root cause.
Constraints: do not modify tests or build files; change as few lines as possible; the diff must apply to HEAD.
Use read_source / get_commit_diff if needed, then call submit_patch.{feedback}"""

SUBMIT_REPORT = {
    "name": "submit_report",
    "description": "Submit the final structured root cause report.",
    "input_schema": RootCauseReport.model_json_schema(),
}
SUBMIT_PATCH = {
    "name": "submit_patch",
    "description": "Submit a candidate patch.",
    "input_schema": PatchProposal.model_json_schema(),
}


class State(TypedDict, total=False):
    transcript: list[dict[str, Any]]
    tool_calls: int
    report: dict[str, Any] | None
    report_attempts: int
    patch_attempts: int
    candidates_tried: list[str]
    last_feedback: str
    verified_patch_id: int | None
    pending_patch_id: int | None
    budget_hit: bool
    status: str
    error: str | None


def make_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "anthropic":
        return AnthropicProvider(settings)
    if settings.llm_provider == "openai":
        return OpenAIProvider(settings)
    return OfflineInvestigator()


class InvestigationRunner:
    def __init__(
        self, investigation_id: int, settings: Settings | None = None, provider: LLMProvider | None = None
    ) -> None:
        self.settings = settings or get_settings()
        self.inv_id = investigation_id
        self.session: Session = SessionLocal()
        inv = self.session.get(Investigation, investigation_id)
        assert inv is not None
        self.incident_id = inv.incident_id
        self.repo = self.settings.target_repo
        self.ledger = EvidenceLedger()
        self.tools = InvestigationTools(self.session, self.incident_id, self.repo, self.ledger)
        self.provider = provider or make_provider(self.settings)
        self.patcher = OfflinePatcher(self.repo)
        self._seq = max([st.seq for st in inv.steps], default=0)  # continue the timeline on retries
        self.usage: dict[str, int] = {"llm_calls": 0, "input_tokens": 0, "output_tokens": 0}
        self.started = time.monotonic()

    def _count(self, resp) -> None:
        if isinstance(self.provider, OfflineInvestigator):
            return
        u = resp.usage or {}
        self.usage["llm_calls"] += 1
        self.usage["input_tokens"] += int(u.get("input_tokens", u.get("prompt_tokens", 0)) or 0)
        self.usage["output_tokens"] += int(u.get("output_tokens", u.get("completion_tokens", 0)) or 0)

    # -------------------------------------------------------------------- persistence --
    def emit(self, kind: str, title: str, detail: dict[str, Any] | None = None) -> None:
        self._seq += 1
        with SessionLocal() as s:
            s.add(
                InvestigationStep(
                    investigation_id=self.inv_id,
                    seq=self._seq,
                    kind=kind,
                    title=title[:250],
                    detail=json.loads(json.dumps(detail or {}, default=str)),
                )
            )
            s.commit()

    def _head(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()

    # ------------------------------------------------------------------------- nodes --
    def bootstrap(self, state: State) -> State:
        self.emit(
            "node", "Investigation started", {"provider": self.provider.name, "incident_id": self.incident_id}
        )
        return {
            "transcript": [
                {
                    "role": "user",
                    "content": f"Investigate incident {self.incident_id}. "
                    "Start with the overview and localization results.",
                }
            ],
            "tool_calls": 0,
            "report_attempts": 0,
            "patch_attempts": 0,
            "candidates_tried": [],
            "status": "running",
        }

    def agent(self, state: State) -> State:
        system = SYSTEM_PROMPT.format(incident_id=self.incident_id)
        resp = self.provider.step(system, state["transcript"], TOOL_SPECS + [SUBMIT_REPORT])
        self._count(resp)
        msg = {
            "role": "assistant",
            "content": resp.text,
            "tool_calls": [{"id": c.id, "name": c.name, "input": c.input} for c in resp.tool_calls],
        }
        if resp.text:
            self.emit("thought", resp.text[:200], {"text": resp.text})
        return {"transcript": state["transcript"] + [msg]}

    def route_agent(self, state: State) -> str:
        last = state["transcript"][-1]
        calls = last.get("tool_calls") or []
        if any(c["name"] == "submit_report" for c in calls):
            return "validate"
        if calls and state["tool_calls"] < self.settings.agent_max_tool_calls:
            return "tools"
        if calls:
            return "validate" if state.get("budget_hit") else "budget_exhausted"
        # no tool call and no report: nudge once via validate with an empty report
        return "validate"

    def run_tools(self, state: State) -> State:
        transcript = list(state["transcript"])
        n = state["tool_calls"]
        for c in transcript[-1]["tool_calls"]:
            t0 = time.monotonic()
            result = self.tools.call(c["name"], c["input"])
            n += 1
            content = json.dumps(result, default=str)
            transcript.append(
                {"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": content[:30000]}
            )
            self.emit(
                "tool_call",
                f"{c['name']}({', '.join(f'{k}={v}' for k, v in c['input'].items())})",
                {
                    "tool": c["name"],
                    "input": c["input"],
                    "output": result,
                    "ms": round((time.monotonic() - t0) * 1000, 1),
                },
            )
        return {"transcript": transcript, "tool_calls": n}

    def validate(self, state: State) -> State:
        last = state["transcript"][-1]
        call = next((c for c in last.get("tool_calls") or [] if c["name"] == "submit_report"), None)
        attempts = state["report_attempts"] + 1
        errors: list[str]
        if call is None:
            errors = ["You must call submit_report with a structured report."]
        else:
            try:
                report = RootCauseReport.model_validate(call["input"])
                result = validate_report(report, self.ledger, self.session, self.incident_id)
                errors = result.errors
            except ValidationError as exc:
                errors = [f"schema: {e['loc']}: {e['msg']}" for e in exc.errors()][:10]
        if not errors:
            self.emit(
                "validation",
                "Evidence validation passed",
                {"cited_refs": len(report.evidence_chain), "ledger_size": len(self.ledger.refs)},
            )
            return {"report": report.model_dump(), "report_attempts": attempts}
        self.emit("validation", f"Report rejected ({len(errors)} problems)", {"errors": errors})
        transcript = list(state["transcript"])
        if call is not None:
            transcript.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "name": "submit_report",
                    "content": json.dumps({"accepted": False, "errors": errors}),
                }
            )
        else:
            transcript.append({"role": "user", "content": "\n".join(errors)})
        return {"transcript": transcript, "report": None, "report_attempts": attempts}

    def route_validate(self, state: State) -> str:
        if state.get("report"):
            return "plan_fix"
        return "agent" if state["report_attempts"] < 3 else "fail"

    def plan_fix(self, state: State) -> State:
        r = state["report"] or {}
        self._persist_report(r, "diagnosed")
        self.emit(
            "node",
            f"Root cause: {r.get('suspected_service')} ({r.get('fault_category')}, "
            f"confidence {r.get('confidence_label')})",
            {"report": r},
        )
        return {}

    def route_fix(self, state: State) -> str:
        r = state["report"] or {}
        if r.get("remediation") in ("patch", "config_change", "rollback") and r.get("commit_hashes"):
            return "propose_patch"
        self.emit(
            "node",
            "No code-level fix indicated",
            {"remediation": r.get("remediation"), "next_step": r.get("recommended_next_step")},
        )
        return "finalize"

    def propose_patch(self, state: State) -> State:
        attempt = state["patch_attempts"] + 1
        proposal = self._next_proposal(state)
        if proposal is None:
            self.emit("patch", "No further patch candidates", {"attempt": attempt})
            return {"patch_attempts": attempt, "last_feedback": "exhausted"}
        problems = policy_violations(proposal.unified_diff)
        if not problems:
            tmp = Path(self.settings.data_dir) / "runtime" / f"apply-check-{self.inv_id}"
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            snapshot(self.repo, self._head(), tmp)
            ok, err = apply_patch(tmp, proposal.unified_diff, check_only=True)
            shutil.rmtree(tmp, ignore_errors=True)
            if not ok:
                problems = [f"does not apply: {err[:300]}"]
        patch = Patch(
            investigation_id=self.inv_id,
            incident_id=self.incident_id,
            iteration=attempt,
            files=proposal.files,
            diff=proposal.unified_diff,
            rationale=proposal.rationale,
            evidence=proposal.evidence_refs,
            base_commit=self._head(),
            status="rejected" if problems else "proposed",
        )
        self.session.add(patch)
        self.session.commit()
        self.emit(
            "patch",
            f"Candidate patch #{attempt} for {', '.join(proposal.files)}",
            {"patch_id": patch.id, "rationale": proposal.rationale, "problems": problems},
        )
        return {
            "patch_attempts": attempt,
            "candidates_tried": state["candidates_tried"] + [proposal.unified_diff],
            "last_feedback": "; ".join(problems) if problems else "",
            "pending_patch_id": patch.id,
        }

    def _next_proposal(self, state: State) -> PatchProposal | None:
        tried = set(state["candidates_tried"])
        if isinstance(self.provider, OfflineInvestigator):
            for cand in self.patcher.candidates(state["report"] or {}):
                if cand.unified_diff not in tried:
                    return cand
            return None
        feedback = (
            f"\nPrevious candidate failed: {state['last_feedback']}" if state.get("last_feedback") else ""
        )
        transcript: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": PATCH_PROMPT.format(
                    incident_id=self.incident_id,
                    report=json.dumps(state["report"], indent=1),
                    feedback=feedback,
                ),
            }
        ]
        allowed = [t for t in TOOL_SPECS if t["name"] in ("read_source", "get_commit_diff")] + [SUBMIT_PATCH]
        for _ in range(6):
            resp = self.provider.step("You write minimal, correct patches.", transcript, allowed)
            self._count(resp)
            calls: list[dict[str, Any]] = [
                {"id": c.id, "name": c.name, "input": c.input} for c in resp.tool_calls
            ]
            transcript.append({"role": "assistant", "content": resp.text, "tool_calls": calls})
            for c in calls:
                if c["name"] == "submit_patch":
                    try:
                        return PatchProposal.model_validate(c["input"])
                    except ValidationError as exc:
                        transcript.append(
                            {
                                "role": "tool",
                                "tool_call_id": c["id"],
                                "name": c["name"],
                                "content": json.dumps({"error": str(exc)[:500]}),
                            }
                        )
                        continue
                out = self.tools.call(c["name"], c["input"])
                transcript.append(
                    {
                        "role": "tool",
                        "tool_call_id": c["id"],
                        "name": c["name"],
                        "content": json.dumps(out, default=str)[:20000],
                    }
                )
            if not calls:
                break
        return None

    def run_verify(self, state: State) -> State:
        patch_id = state.get("pending_patch_id")
        patch = self.session.get(Patch, patch_id) if patch_id else None
        if patch is None or patch.status == "rejected":
            return {}
        patch.status = "verifying"
        self.session.commit()
        self.emit("verification", f"Verifying patch #{patch.iteration} in sandbox", {"patch_id": patch.id})
        try:
            backend = select_backend(self.settings)
        except SandboxUnavailable as exc:
            patch.status = "rejected"
            self.session.add(
                VerificationRun(
                    patch_id=patch.id, status="error", sandbox="none", verdict_reason=str(exc), duration_s=0.0
                )
            )
            self.session.commit()
            self.emit("verification", "Sandbox unavailable", {"error": str(exc)})
            return {"last_feedback": str(exc), "patch_attempts": 99}
        v = verify(self.repo, patch.base_commit, patch.diff, backend)
        run = VerificationRun(
            patch_id=patch.id,
            status=v.status,
            sandbox=v.sandbox,
            baseline=v.baseline,
            patched=v.patched,
            verdict_reason=v.reason,
            checks=v.checks,
            log=v.log[-60000:],
            duration_s=v.duration_s,
        )
        self.session.add(run)
        patch.status = "verified" if v.status == "passed" else "rejected"
        self.session.commit()
        self.emit(
            "verification",
            f"Patch #{patch.iteration} {'VERIFIED' if v.status == 'passed' else 'REJECTED'}: {v.reason}",
            {
                "patch_id": patch.id,
                "status": v.status,
                "new_failures": v.new_failures[:10],
                "fixed": v.fixed_tests[:10],
                "sandbox": v.sandbox,
                "seconds": v.duration_s,
            },
        )
        if v.status == "passed":
            return {"verified_patch_id": patch.id}
        return {
            "last_feedback": v.reason
            + ("; failing: " + ", ".join(v.new_failures[:8]) if v.new_failures else "")
        }

    def route_verify(self, state: State) -> str:
        if state.get("verified_patch_id"):
            return "finalize"
        if state.get("last_feedback") == "exhausted":
            return "finalize"
        if state["patch_attempts"] < self.settings.agent_max_patch_iterations:
            return "propose_patch"
        return "finalize"

    def finalize(self, state: State) -> State:
        inv = self.session.get(Investigation, self.inv_id)
        inc = self.session.get(Incident, self.incident_id)
        assert inv is not None and inc is not None
        inv.status = "completed"
        inv.finished_at = datetime.now(UTC)
        inv.tool_calls = state.get("tool_calls", 0)
        inc.status = "fix_verified" if state.get("verified_patch_id") else "diagnosed"
        elapsed = round(time.monotonic() - self.started, 2)
        inv.report = {
            **(inv.report or {}),
            "investigation_seconds": elapsed,
            "verified_patch_id": state.get("verified_patch_id"),
            "patch_attempts": state.get("patch_attempts", 0),
            "usage": self.usage,
        }
        self.session.commit()
        self.emit(
            "node",
            "Investigation completed",
            {"seconds": elapsed, "verified_patch_id": state.get("verified_patch_id")},
        )
        return {"status": "completed"}

    def fail(self, state: State) -> State:
        inv = self.session.get(Investigation, self.inv_id)
        assert inv is not None
        inv.status = "failed"
        inv.error = "report failed evidence validation after 3 attempts"
        inv.finished_at = datetime.now(UTC)
        self.session.commit()
        self.emit("node", "Investigation failed", {"error": inv.error})
        return {"status": "failed"}

    def budget_exhausted(self, state: State) -> State:
        transcript = state["transcript"] + [
            {"role": "user", "content": "Tool budget exhausted. Call submit_report now."}
        ]
        last = state["transcript"][-1]
        for c in last.get("tool_calls") or []:
            transcript.insert(
                -1,
                {
                    "role": "tool",
                    "tool_call_id": c["id"],
                    "name": c["name"],
                    "content": json.dumps({"error": "tool budget exhausted"}),
                },
            )
        self.emit("node", "Tool budget exhausted", {})
        return {"transcript": transcript, "budget_hit": True}

    def _persist_report(self, report: dict[str, Any], incident_status: str) -> None:
        inv = self.session.get(Investigation, self.inv_id)
        inc = self.session.get(Incident, self.incident_id)
        assert inv is not None and inc is not None
        inv.report = {**report, "evidence_index": self.ledger.refs}
        inc.status = incident_status
        self.session.commit()

    # ------------------------------------------------------------------------- graph --
    def build(self):
        g = Workflow()
        g.add_node("bootstrap", self.bootstrap)
        g.add_node("agent", self.agent)
        g.add_node("tools", self.run_tools)
        g.add_node("validate", self.validate)
        g.add_node("plan_fix", self.plan_fix)
        g.add_node("propose_patch", self.propose_patch)
        g.add_node("verify", self.run_verify)
        g.add_node("finalize", self.finalize)
        g.add_node("fail", self.fail)
        g.add_node("budget_exhausted", self.budget_exhausted)
        g.set_entry_point("bootstrap")
        g.add_edge("bootstrap", "agent")
        g.add_conditional_edges("agent", self.route_agent, ["tools", "validate", "budget_exhausted"])
        g.add_edge("tools", "agent")
        g.add_edge("budget_exhausted", "agent")
        g.add_conditional_edges("validate", self.route_validate, ["plan_fix", "agent", "fail"])
        g.add_conditional_edges("plan_fix", self.route_fix, ["propose_patch", "finalize"])
        g.add_edge("propose_patch", "verify")
        g.add_conditional_edges("verify", self.route_verify, ["propose_patch", "finalize"])
        g.add_edge("finalize", END)
        g.add_edge("fail", END)
        return g.compile()

    def run(self) -> State:
        inv = self.session.get(Investigation, self.inv_id)
        assert inv is not None
        inv.status = "running"
        inc = self.session.get(Incident, self.incident_id)
        assert inc is not None
        inc.status = "investigating"
        self.session.commit()
        try:
            return self.build().invoke({}, {"recursion_limit": 120})
        except Exception as exc:
            log.exception("investigation crashed")
            self.session.rollback()
            inv = self.session.get(Investigation, self.inv_id)
            assert inv is not None
            inv.status, inv.error, inv.finished_at = (
                "failed",
                f"{type(exc).__name__}: {exc}",
                datetime.now(UTC),
            )
            self.session.commit()
            self.emit("node", "Investigation crashed", {"error": str(exc)})
            raise
        finally:
            self.session.close()


def start_investigation(
    session: Session, incident_id: int, settings: Settings | None = None, *, commit: bool = True
) -> Investigation:
    settings = settings or get_settings()
    provider = settings.llm_provider if settings.llm_provider != "offline" else "offline-heuristic"
    inv = Investigation(incident_id=incident_id, status="queued", provider=provider)
    session.add(inv)
    if commit:
        session.commit()
    else:
        session.flush()
    return inv


def run_investigation(investigation_id: int, on_done: Callable[[], None] | None = None) -> None:
    try:
        InvestigationRunner(investigation_id).run()
    finally:
        if on_done:
            on_done()
