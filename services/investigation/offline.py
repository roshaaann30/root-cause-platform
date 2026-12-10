"""Deterministic offline investigator and patcher (no LLM / no API key required).

This is *not* a mock that returns canned answers: it is a rule-based investigation policy that
drives the same tools, through the same LangGraph loop, and must pass the same evidence
validator and sandbox verification as an LLM. It fuses four independent signals:

1. learned/heuristic localization rankings,
2. error-origin analysis of traces (deepest span that recorded an error),
3. error-origin analysis of logs (unhandled exceptions vs. propagated dependency failures),
4. change correlation (deployments of a candidate shortly before the incident).

Its conclusions are only as good as those signals, and it says so through the confidence
score and the alternatives it lists.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from rcp.config import get_settings
from services.investigation.providers import LLMProvider, ProviderResponse, ToolCall
from services.investigation.schemas import PatchProposal

_DEP_FAIL = re.compile(r"dependency call failed: (?P<dep>[\w-]+) returned (?P<status>\d+)")
_DB_FAIL = re.compile(r"could not connect to (?P<db>[\w-]+)")
_POOL = re.compile(r"connection pool exhausted \(size=(?P<size>\d+)\)")
_TIMEOUT_DEP = re.compile(r"timeout calling (?P<dep>[\w-]+)")


def _results(transcript: list[dict[str, Any]]) -> dict[str, list[tuple[dict, dict]]]:
    """tool name -> [(input, parsed output)] from the transcript."""
    calls: dict[str, dict] = {}
    out: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for m in transcript:
        if m["role"] == "assistant":
            for c in m.get("tool_calls", []):
                calls[c["id"]] = c
        elif m["role"] == "tool":
            c = calls.get(m["tool_call_id"], {"input": {}})
            try:
                out[m["name"]].append((c["input"], json.loads(m["content"])))
            except json.JSONDecodeError:
                continue
    return out


class OfflineInvestigator(LLMProvider):
    name = "offline-heuristic"

    def __init__(self) -> None:
        self._n = 0

    def _call(self, name: str, **kw: Any) -> ProviderResponse:
        self._n += 1
        return ProviderResponse(text="", tool_calls=[ToolCall(f"off-{self._n}", name, kw)])

    def step(self, system, transcript, tools):
        R = _results(transcript)
        done = {(n, json.dumps(i, sort_keys=True)) for n, lst in R.items() for i, _ in lst}

        def need(name: str, **kw: Any) -> bool:
            return (name, json.dumps(kw, sort_keys=True)) not in done

        if need("get_incident_overview"):
            return self._call("get_incident_overview")
        if need("get_localization"):
            return self._call("get_localization")
        cands = self.candidates(R)
        for c in cands[:3]:
            if need("get_service_metrics", service=c):
                return self._call("get_service_metrics", service=c)
        if need("search_logs", level="ERROR", limit=12):
            return self._call("search_logs", level="ERROR", limit=12)
        signals = self.signals(R, cands)
        probe = signals["leader"]
        if probe and need("get_error_traces", service=probe, limit=5):
            return self._call("get_error_traces", service=probe, limit=5)
        traces = [o["trace_ids"][0] for _, o in R.get("get_error_traces", []) if o.get("trace_ids")]
        if probe and not traces:  # no failing requests: follow the slowest ones instead
            if need("get_slow_traces", service=probe, limit=5):
                return self._call("get_slow_traces", service=probe, limit=5)
            traces = [
                o["slowest"][0]["trace_id"] for _, o in R.get("get_slow_traces", []) if o.get("slowest")
            ]
        for t in traces[:1]:
            if need("get_trace", trace_id=t):
                return self._call("get_trace", trace_id=t)
        if need("list_deployments"):
            return self._call("list_deployments")
        signals = self.signals(R, cands)
        dep = signals["deploy"].get(signals["suspect"])
        if dep and need("get_commit_diff", commit=dep["commit"]):
            return self._call("get_commit_diff", commit=dep["commit"])
        frame = signals["frame"]
        if frame and need(
            "read_source", path=frame["file"], start=max(1, frame["line"] - 12), end=frame["line"] + 8
        ):
            return self._call(
                "read_source", path=frame["file"], start=max(1, frame["line"] - 12), end=frame["line"] + 8
            )
        report = self.build_report(R, cands, signals)
        return ProviderResponse(
            text="Evidence gathered; submitting report.",
            tool_calls=[ToolCall(f"off-{self._n + 1}", "submit_report", report)],
        )

    # ---------------------------------------------------------------- signal fusion --
    @staticmethod
    def candidates(R) -> list[str]:
        loc = R["get_localization"][-1][1]["rankings"] if R.get("get_localization") else {}
        primary = get_settings().localization_model
        # the primary learned ranker leads; the other learned rankers share the weight the second model had
        # before the MLP became the default (0.8 in total), so adding models does not change the fusion balance
        weights = {
            "mlp": 0.4,
            "graphsage": 0.4,
            "gat": 0.4,
            "graph_deepest_anomalous": 0.7,
            "graph_pagerank": 0.6,
            "zscore_sum": 0.4,
            primary: 1.0,
        }
        score: dict[str, float] = defaultdict(float)
        for method, ranking in loc.items():
            for i, row in enumerate(ranking[:5]):
                score[row["service"]] += weights.get(method, 0.3) / (i + 1)
        return [s for s, _ in sorted(score.items(), key=lambda kv: -kv[1])]

    def signals(self, R, cands: list[str]) -> dict[str, Any]:
        votes: dict[str, dict[str, float]] = defaultdict(dict)
        if cands:
            votes[cands[0]]["localization"] = 1.0
        log_refs: dict[str, list[str]] = defaultdict(list)
        frames: dict[str, list[dict]] = defaultdict(list)
        hints: dict[str, list[str]] = defaultdict(list)
        for _, out in R.get("search_logs", []):
            for g in out.get("groups", []):
                svc, msg, exc = g["service"], g["message"], g.get("exception_tail") or ""
                if (m := _DEP_FAIL.search(msg)) or (m := _TIMEOUT_DEP.search(msg + exc)):
                    votes[m.group("dep")]["logs_downstream"] = (
                        votes[m.group("dep")].get("logs_downstream", 0) + 0.25
                    )
                    continue
                if m := _DB_FAIL.search(exc):
                    votes[m.group("db")]["logs_origin"] = 1.0
                    log_refs[m.group("db")].append(g["example_ref"])
                    hints[m.group("db")].append("database connection failures")
                    continue
                if g["level"] == "ERROR" and msg.startswith("unhandled error"):
                    votes[svc]["logs_origin"] = 1.0
                    log_refs[svc].append(g["example_ref"])
                    frames[svc] += [f for f in g.get("frames", []) if f["file"].startswith("shopapp/")]
                    if _POOL.search(exc):
                        hints[svc].append("connection pool exhaustion")
        trace_origin = None
        for _, out in R.get("get_trace", []):
            d = out.get("deepest_error")
            if d:
                origin = d["peer"] if d.get("kind") == "CLIENT" and d.get("peer") else d["service"]
            elif out.get("slowest_self_time"):
                origin = out["slowest_self_time"]["service"]  # latency incidents: where the time is spent
            else:
                continue
            votes[origin]["trace_origin"] = 1.0
            trace_origin = origin
        deploy: dict[str, dict] = {}
        for _, out in R.get("list_deployments", []):
            for d in out.get("deployments", []):
                if -30 <= d["seconds_before_incident"] <= 900:  # onset is window-floored
                    deploy[d["service"]] = d
                    votes[d["service"]]["recent_deploy"] = 0.75
        for svc in list(votes):
            if votes[svc].get("logs_origin") and svc in deploy:
                votes[svc]["deploy_and_errors"] = 0.5
        totals = {s: sum(v.values()) for s, v in votes.items()}
        ranked = sorted(totals, key=lambda s: (-totals[s], cands.index(s) if s in cands else 99))
        suspect = ranked[0] if ranked else (cands[0] if cands else None)
        frame = frames[suspect][-1] if suspect and frames.get(suspect) else None
        leader = ranked[0] if ranked else (cands[0] if cands else None)
        return {
            "votes": votes,
            "totals": totals,
            "ranked": ranked,
            "suspect": suspect,
            "leader": leader,
            "deploy": deploy,
            "log_refs": log_refs,
            "frame": frame,
            "hints": hints,
            "trace_origin": trace_origin,
        }

    def build_report(self, R, cands: list[str], sig: dict[str, Any]) -> dict[str, Any]:
        overview = R["get_incident_overview"][-1][1]
        suspect = sig["suspect"]
        metrics = {i["service"]: o for i, o in R.get("get_service_metrics", [])}
        evidence: list[dict[str, str]] = []
        loc = R["get_localization"][-1][1]["rankings"]
        configured = get_settings().localization_model
        primary = configured if configured in loc else next(iter(loc), None)
        if primary:
            rank = next((i + 1 for i, r in enumerate(loc[primary]) if r["service"] == suspect), None)
            prob = next((r["score"] for r in loc[primary] if r["service"] == suspect), None)
            evidence.append(
                {
                    "ref": f"localization:{primary}",
                    "observation": f"{primary} ranks {suspect} #{rank or '>5'}"
                    + (f" (p={prob:.2f})" if prob is not None and rank else ""),
                }
            )
        m = metrics.get(suspect)
        if m and m.get("incident"):
            b, c = m["baseline"], m["incident"]
            evidence.append(
                {
                    "ref": m["ref"],
                    "observation": f"{suspect} error rate {b.get('error_rate', 0):.1%} -> {c.get('error_rate', 0):.1%}, "
                    f"p95 {b.get('p95_ms')} ms -> {c.get('p95_ms')} ms",
                }
            )
        for ref in sig["log_refs"].get(suspect, [])[:2]:
            msg = next(
                (g for _, o in R.get("search_logs", []) for g in o["groups"] if g["example_ref"] == ref), None
            )
            tail = (msg.get("exception_tail") or "").strip().splitlines()[-1:] if msg else []
            what = tail[0] if tail else (msg["message"] if msg else "error")
            evidence.append({"ref": ref, "observation": f"{suspect} logs unhandled exception: {what}"})
        trace_ids = []
        for _, out in R.get("get_trace", []):
            d, slow = out.get("deepest_error"), out.get("slowest_self_time")
            if d:
                trace_ids.append(out["trace_id"])
                evidence.append(
                    {
                        "ref": out["ref"],
                        "observation": f"deepest failing span in trace is {d['service']} '{d['name']}'"
                        + (f" ({d['exception']})" if d.get("exception") else ""),
                    }
                )
            elif slow:
                trace_ids.append(out["trace_id"])
                evidence.append(
                    {
                        "ref": out["ref"],
                        "observation": f"in a slow request ({out['total_ms']} ms end to end) the most time is spent in "
                        f"{slow['service']} ({slow['self_ms']} ms self time in '{slow['span']}')",
                    }
                )
        for _, out in R.get("get_slow_traces", []):
            if out["service"] == suspect and out.get("slowest"):
                evidence.append(
                    {
                        "ref": out["slowest"][0]["ref"],
                        "observation": f"slowest {suspect} requests take {out['slowest'][0]['duration_ms']} ms vs a "
                        f"pre-incident median of {out['baseline_median_ms']} ms",
                    }
                )
        anomalies = R["get_incident_overview"][-1][1].get("anomalies_by_service", {}).get(suspect, [])
        if anomalies:
            a = anomalies[0]
            evidence.append(
                {
                    "ref": a["ref"],
                    "observation": f"{a['detector']} detector flagged {suspect} ({a['metric']}, score {a['score']})",
                }
            )
        commits, code_location = [], None
        dep = sig["deploy"].get(suspect)
        category, remediation = "unknown", "none"
        if dep:
            lag = dep["seconds_before_incident"]
            when = f"{lag}s before onset" if lag >= 0 else "within the first anomalous window"
            evidence.append(
                {
                    "ref": dep["ref"],
                    "observation": f"{suspect} was redeployed {when} with commit {dep['commit'][:8]} '{dep['message']}'",
                }
            )
            diff_out = next(
                (o for i, o in R.get("get_commit_diff", []) if i.get("commit") == dep["commit"]), None
            )
            if diff_out:
                commits.append(diff_out["hash"])
                files = diff_out["files"]
                evidence.append({"ref": diff_out["ref"], "observation": f"commit changes {', '.join(files)}"})
                if any(f.startswith("config/") for f in files) and not any(
                    f.startswith(f"shopapp/{suspect}") for f in files
                ):
                    category, remediation = "configuration_change", "config_change"
                    code_location = {"file": next(f for f in files if f.startswith("config/")), "line": None}
                else:
                    category, remediation = "code_change", "patch"
        frame = sig["frame"]
        if frame:
            src = next((o for i, o in R.get("read_source", []) if i.get("path") == frame["file"]), None)
            if src:
                evidence.append(
                    {
                        "ref": src["ref"],
                        "observation": f"exception raised at {frame['file']}:{frame['line']} "
                        f"in {frame['function']}()",
                    }
                )
            if category == "code_change":
                code_location = {"file": frame["file"], "line": frame["line"]}
        c_metrics = metrics.get(suspect, {}).get("incident", {})
        b_metrics = metrics.get(suspect, {}).get("baseline", {})
        hints = sig["hints"].get(suspect, [])
        if category == "unknown":
            if "database connection failures" in hints:
                category, remediation = "dependency_failure", "infrastructure"
            elif (
                "connection pool exhaustion" in hints
                or _ratio(c_metrics, b_metrics, "cpu_percent") > 2
                or _ratio(c_metrics, b_metrics, "memory_mb") > 1.4
            ):
                category, remediation = "resource_exhaustion", "infrastructure"
            elif c_metrics.get("error_rate", 0) - b_metrics.get("error_rate", 0) > 0.02:
                category, remediation = "error_spike", "infrastructure"
            elif _ratio(c_metrics, b_metrics, "p95_ms") > 1.5:
                category, remediation = "latency_degradation", "infrastructure"

        agree = len(sig["votes"].get(suspect, {}))
        confidence = round(min(0.95, 0.3 + 0.15 * agree), 2)
        label = "high" if confidence >= 0.75 else ("medium" if confidence >= 0.5 else "low")
        alternatives: list[dict[str, str]] = []
        for other in [s for s in (sig["ranked"] + cands) if s != suspect][:3]:
            if any(a["service"] == other for a in alternatives):
                continue
            v = sig["votes"].get(other, {})
            om = metrics.get(other, {}).get("incident", {})
            why = []
            if "logs_downstream" in v:
                why.append("callers report its failures, but it also needs its own origin evidence")
            if not v.get("logs_origin"):
                why.append("no unhandled exceptions of its own in the incident window")
            if not v.get("trace_origin"):
                why.append("not the deepest failing span in sampled traces")
            if other not in sig["deploy"]:
                why.append("no recent deployment")
            alternatives.append(
                {
                    "service": other,
                    "explanation": f"{other} is also anomalous (error rate {om.get('error_rate', 'n/a')}, "
                    f"p95 {om.get('p95_ms', 'n/a')} ms)"
                    if om
                    else f"{other} ranked as a candidate",
                    "why_less_likely": "; ".join(why) or "weaker combined evidence score",
                }
            )
        next_steps = {
            "code_change": f"Review the verified patch for {code_location['file'] if code_location else suspect}, "
            "approve to a staging branch, and add a regression test for the failing input.",
            "configuration_change": "Restore the previous configuration value, then add capacity validation for it in CI.",
            "dependency_failure": f"Check {suspect} health (connections, failover, credentials) and the network path.",
            "resource_exhaustion": f"Inspect {suspect} CPU/memory profiles and pool settings; scale out or roll back.",
            "latency_degradation": f"Profile {suspect} and its downstream calls; compare with the last known-good build.",
            "error_spike": f"Inspect {suspect} error logs and upstream dependencies for transient faults.",
            "unknown": "Collect more telemetry (profiles, debug logs) for the top candidates.",
        }
        summary_bits = [f"{suspect} is the most likely origin of incident {overview['incident_id']}"]
        if dep:
            summary_bits.append(
                f"it began right after deployment of {dep['commit'][:8]} ('{dep['message']}')"
            )
        if frame:
            summary_bits.append(f"failing requests raise in {frame['file']}:{frame['line']}")
        if hints:
            summary_bits.append("symptoms indicate " + ", ".join(sorted(set(hints))))
        return {
            "incident_id": overview["incident_id"],
            "suspected_service": suspect,
            "fault_category": category,
            "summary": "; ".join(summary_bits) + ".",
            "evidence_chain": evidence,
            "trace_ids": trace_ids[:3],
            "log_refs": sig["log_refs"].get(suspect, [])[:3],
            "commit_hashes": commits,
            "confidence": confidence,
            "confidence_label": label,
            "alternative_explanations": alternatives
            or [
                {
                    "service": "n/a",
                    "explanation": "no other candidate anomalous",
                    "why_less_likely": "single anomalous service",
                }
            ],
            "recommended_next_step": next_steps[category],
            "code_location": code_location,
            "remediation": remediation,
        }


def _ratio(cur: dict, base: dict, key: str) -> float:
    try:
        return float(cur[key]) / max(1e-6, float(base[key]))
    except (KeyError, TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------------- patching --
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def split_hunks(file_diff: str) -> tuple[str, list[tuple[int, int, str]]]:
    """-> (header, [(old_start, old_len, hunk_text)])"""
    first = _HUNK.search(file_diff)
    if not first:
        return file_diff, []
    header = file_diff[: first.start()]
    hunks, positions = [], [m for m in _HUNK.finditer(file_diff)]
    for i, m in enumerate(positions):
        end = positions[i + 1].start() if i + 1 < len(positions) else len(file_diff)
        hunks.append((int(m.group(1)), int(m.group(2) or 1), file_diff[m.start() : end]))
    return header, hunks


class OfflinePatcher:
    """Generates candidate *reverting* patches for a suspicious commit, smallest first."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def candidates(self, report: dict[str, Any]) -> list[PatchProposal]:
        if report.get("remediation") not in ("patch", "config_change", "rollback") or not report.get(
            "commit_hashes"
        ):
            return []
        commit = report["commit_hashes"][0]
        files = [f for f in _git(self.repo, "show", "--name-only", "--format=", commit).splitlines() if f]
        code_files = [f for f in files if not f.startswith("tests/")]
        loc = report.get("code_location") or {}
        out: list[PatchProposal] = []
        refs = [e["ref"] for e in report["evidence_chain"]]
        target = loc.get("file") if loc.get("file") in code_files else (code_files[0] if code_files else None)
        if target:
            rev = _git(self.repo, "diff", "--no-color", f"{commit}", f"{commit}^", "--", target)
            header, hunks = split_hunks(rev)
            line = loc.get("line")
            if line and len(hunks) > 1:
                sel = [h for s, n, h in hunks if s <= line < s + max(n, 1)]
                if sel:
                    out.append(
                        PatchProposal(
                            files=[target],
                            unified_diff=header + "".join(sel),
                            evidence_refs=refs,
                            rationale=(
                                f"Revert only the hunk of commit {commit[:8]} that contains the failing line "
                                f"{target}:{line} (where the traced exception is raised), restoring the previous "
                                "behaviour of that code path while keeping the rest of the change."
                            ),
                        )
                    )
            out.append(
                PatchProposal(
                    files=[target],
                    unified_diff=rev,
                    evidence_refs=refs,
                    rationale=(
                        f"Revert commit {commit[:8]}'s changes to {target}, which correlate with the incident onset "
                        "and contain the code path raising the observed exception."
                    ),
                )
            )
        if len(code_files) > 1:
            full = _git(self.repo, "diff", "--no-color", f"{commit}", f"{commit}^", "--", *code_files)
            out.append(
                PatchProposal(
                    files=code_files,
                    unified_diff=full,
                    evidence_refs=refs,
                    rationale=f"Revert all non-test changes of commit {commit[:8]}.",
                )
            )
        # de-duplicate identical diffs
        seen, unique = set(), []
        for p in out:
            if p.unified_diff not in seen:
                seen.add(p.unified_diff)
                unique.append(p)
        return unique
