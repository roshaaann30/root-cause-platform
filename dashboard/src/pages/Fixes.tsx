import { useState, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, canReview, type Patch, type SuiteResult } from "../lib/api";
import { useAuth } from "../lib/auth";
import { dateTime, duration, shortSha } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { DiffView } from "../components/Diff";
import { EvidenceProvider, EvidenceTag } from "../components/Evidence";
import { Button, Empty, ErrorNote, Page, Panel, Status } from "../components/ui";

export function FixesPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const list = useAsync(() => api.patches(), [], 4000);
  const selected = id ? Number(id) : list.data?.find((p) => p.status === "verified")?.id ?? list.data?.[0]?.id;
  return (
    <Page title="Fix verification" lead="Every candidate patch runs against the unit and integration tests in an isolated sandbox, before and after the change. Only verified patches can be approved, and approval creates a staging branch, never a production change.">
      <ErrorNote error={list.error} />
      {list.data && !list.data.length && <Empty title="No patches yet">Patches are proposed when an investigation traces an incident to a code or configuration change.</Empty>}
      {!!list.data?.length && (
        <div className="grid gap-5 lg:grid-cols-[260px_1fr]">
          <ul className="space-y-1.5">
            {list.data.map((p) => (
              <li key={p.id}>
                <button onClick={() => navigate(`/fixes/${p.id}`)}
                  className={`w-full rounded-md border px-3 py-2 text-left ${p.id === selected ? "border-signal bg-signal-soft" : "border-line bg-surface hover:border-ink-3"}`}>
                  <div className="flex justify-between text-[13px] text-ink-2"><span>Patch {p.id}, candidate {p.iteration}</span><span>#{p.incident_id}</span></div>
                  <div className="mt-0.5 truncate font-mono text-[12.5px]">{p.files.join(", ")}</div>
                  <Status value={p.status} />
                </button>
              </li>
            ))}
          </ul>
          {selected && <PatchDetail id={selected} onChange={list.reload} />}
        </div>
      )}
    </Page>
  );
}

function PatchDetail({ id, onChange }: { id: number; onChange: () => void }) {
  const { data: p, error, reload } = useAsync(() => api.patch(id), [id], 4000);
  if (error) return <ErrorNote error={error} />;
  if (!p) return <div className="text-ink-2">Loading…</div>;
  const v = p.verifications.at(-1);
  return (
    <EvidenceProvider>
      <div className="min-w-0 space-y-5">
        <section className="rounded-md border border-line bg-surface p-5">
          <div className="flex flex-wrap items-center gap-3 text-[13px] text-ink-2">
            <Status value={p.status} />
            <span>for incident <Link className="text-signal hover:underline" to={`/incidents/${p.incident_id}`}>#{p.incident_id}</Link></span>
            <span>investigation <Link className="text-signal hover:underline" to={`/investigations/${p.investigation_id}`}>{p.investigation_id}</Link></span>
            <span>against commit <span className="font-mono">{shortSha(p.base_commit)}</span></span>
          </div>
          <h2 className="mt-2 text-[20px] font-semibold">{v ? v.verdict_reason : "Not verified yet"}</h2>
          <p className="mt-1.5 max-w-[80ch] text-ink-2">{p.rationale}</p>
          {!!p.evidence.length && <div className="mt-3 flex flex-wrap gap-1.5">{p.evidence.map((e) => <EvidenceTag key={e} refId={e} />)}</div>}
        </section>

        {v && <TestComparison baseline={v.baseline} patched={v.patched} sandbox={v.sandbox} seconds={v.duration_s} />}

        <Panel title="Proposed change" aside={<span className="font-mono text-[12.5px] text-ink-2">{p.files.join(", ")}</span>} pad={false}>
          <DiffView diff={p.diff} />
        </Panel>

        <ReviewPanel patch={p} onDone={() => { reload(); onChange(); }} />

        {v && (
          <Panel title="Sandbox output">
            <pre className="scroll-thin max-h-[380px] overflow-auto rounded border border-line bg-[#1a232e] p-3 font-mono text-[11.5px] leading-relaxed text-[#d7dee6]">{v.log || "(no output)"}</pre>
          </Panel>
        )}
      </div>
    </EvidenceProvider>
  );
}

function TestComparison({ baseline, patched, sandbox, seconds }: { baseline: Record<string, SuiteResult>; patched: Record<string, SuiteResult>; sandbox: string; seconds: number }) {
  const suites = [...new Set([...Object.keys(baseline), ...Object.keys(patched)])];
  if (!suites.length) return <Panel title="Test results"><p className="text-ink-2">Tests did not run: the patch was rejected before execution.</p></Panel>;
  return (
    <Panel title="Test results, before and after the patch" aside={<span className="text-[12.5px] text-ink-3">{sandbox} sandbox, {duration(seconds)}</span>}>
      <div className="grid gap-4 md:grid-cols-2">
        {suites.map((s) => (
          <div key={s} className="min-w-0">
            <div className="mb-2 font-medium">{s === "unit" ? "Unit tests" : "Integration tests"}</div>
            {(["baseline", "patched"] as const).map((which) => {
              const r = (which === "baseline" ? baseline : patched)[s];
              if (!r) return null;
              const total = r.passed + r.failed + r.errors || 1;
              return (
                <div key={which} className="mb-2">
                  <div className="flex justify-between text-[13px]"><span className="text-ink-2">{which === "baseline" ? "Deployed code" : "With patch"}</span>
                    <span><span className="text-ok">{r.passed} passed</span>{r.failed + r.errors > 0 && <span className="text-fault">, {r.failed + r.errors} failed</span>}</span></div>
                  <div className="mt-1 flex h-2 overflow-hidden rounded-full bg-line-2">
                    <div className="bg-ok" style={{ width: `${(r.passed / total) * 100}%` }} />
                    <div className="bg-fault" style={{ width: `${((r.failed + r.errors) / total) * 100}%` }} />
                  </div>
                  {which === "baseline" && r.failing_tests.length > 0 && (
                    <details className="mt-1 text-[12px] text-ink-2"><summary className="cursor-pointer">{r.failing_tests.length} failing on deployed code</summary>
                      <ul className="mt-1 max-h-28 overflow-auto font-mono">{r.failing_tests.map((t) => <li key={t} className="truncate">{t}</li>)}</ul>
                    </details>
                  )}
                  {which === "patched" && r.failing_tests.length > 0 && (
                    <ul className="mt-1 max-h-28 overflow-auto font-mono text-[12px] text-fault">{r.failing_tests.map((t) => <li key={t} className="truncate">{t}</li>)}</ul>
                  )}
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </Panel>
  );
}

export function ReviewPanel({ patch, onDone }: { patch: Patch; onDone: () => void }) {
  const { user } = useAuth();
  const allowed = canReview(user);
  const [comment, setComment] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const decided = patch.approvals?.at(-1);
  const submit = async (decision: "approve" | "decline") => {
    setBusy(true);
    setError(undefined);
    try {
      await api.decide(patch.id, decision, comment.trim());
      onDone();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const onSubmit = (e: FormEvent) => e.preventDefault();

  return (
    <Panel title="Human review">
      {decided ? (
        <div>
          <p><span className="font-medium">{decided.reviewer}</span> {decided.decision} this patch on {dateTime(decided.created_at)}.</p>
          {decided.comment && <p className="mt-1 text-ink-2">"{decided.comment}"</p>}
          {patch.staging_branch && <p className="mt-2 text-[13px]">Committed to staging branch <span className="font-mono">{patch.staging_branch}</span>. Production is unchanged.</p>}
          {patch.status === "approved" && !patch.staging_branch && <p className="mt-2 text-[13px]">Approved. The staging branch is being created by a background job; production is unchanged.</p>}
        </div>
      ) : (
        <form onSubmit={onSubmit} className="space-y-3">
          {patch.status !== "verified" && <p className="text-[13px] text-ink-2">This patch did not pass verification, so it can only be declined.</p>}
          {!allowed && <p className="text-[13px] text-ink-2">Your role ({user?.role ?? "none"}) can view patches but not approve or decline them.</p>}
          <p className="text-[13px] text-ink-2">Decision will be recorded as <span className="font-medium text-ink">{user?.username}</span>.</p>
          <div className="grid gap-3">
            <label className="text-[13px] text-ink-2">Comment
              <input value={comment} onChange={(e) => setComment(e.target.value)} placeholder="optional"
                className="mt-1 block w-full rounded border border-line bg-surface px-2 py-1.5 text-ink" />
            </label>
          </div>
          {error && <p className="text-[13px] text-fault">{error}</p>}
          <div className="flex gap-2">
            <Button onClick={() => submit("approve")} disabled={busy || !allowed || patch.status !== "verified"}>Approve to staging</Button>
            <Button variant="danger" onClick={() => submit("decline")} disabled={busy || !allowed}>Decline</Button>
            <Button variant="secondary" onClick={() => api.reverify(patch.id).then(onDone, (e: Error) => setError(e.message))}
              disabled={busy || !allowed}>Run verification again</Button>
          </div>
        </form>
      )}
    </Panel>
  );
}
