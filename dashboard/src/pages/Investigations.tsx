import { useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, type Investigation, type Step } from "../lib/api";
import { duration, human, time } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { EvidenceProvider, EvidenceTag } from "../components/Evidence";
import { Empty, ErrorNote, Page, Panel, Status } from "../components/ui";

export function InvestigationsPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const list = useAsync(() => api.investigations(), [], 4000);
  const selected = id ? Number(id) : list.data?.[0]?.id;
  return (
    <Page title="Investigations" lead="The agent's evidence chain: every statement links to a log, trace, metric or commit it actually retrieved.">
      <ErrorNote error={list.error} />
      {list.data && !list.data.length && <Empty title="No investigations yet">Open an incident and select Investigate.</Empty>}
      {!!list.data?.length && (
        <div className="grid gap-5 lg:grid-cols-[260px_1fr]">
          <ul className="space-y-1.5">
            {list.data.map((inv) => (
              <li key={inv.id}>
                <button onClick={() => navigate(`/investigations/${inv.id}`)}
                  className={`w-full rounded-md border px-3 py-2 text-left ${inv.id === selected ? "border-signal bg-signal-soft" : "border-line bg-surface hover:border-ink-3"}`}>
                  <div className="flex justify-between text-[13px] text-ink-2"><span>Investigation {inv.id}</span><span>incident #{inv.incident_id}</span></div>
                  <div className="mt-0.5 font-medium">{inv.report?.suspected_service ?? "In progress"}</div>
                  <Status value={inv.status} />
                </button>
              </li>
            ))}
          </ul>
          {selected && <InvestigationDetail id={selected} />}
        </div>
      )}
    </Page>
  );
}

function useLiveSteps(inv: Investigation | undefined): Step[] {
  const [live, setLive] = useState<Step[]>([]);
  const running = inv && (inv.status === "running" || inv.status === "queued");
  useEffect(() => {
    setLive([]);
    if (!inv || !running) return;
    const src = new EventSource(`/api/investigations/${inv.id}/events`);
    src.addEventListener("step", (e) => {
      const st = JSON.parse((e as MessageEvent).data) as Step;
      setLive((prev) => (prev.some((p) => p.seq === st.seq) ? prev : [...prev, st]));
    });
    src.addEventListener("done", () => src.close());
    src.onerror = () => src.close();
    return () => src.close();
  }, [inv?.id, running]);
  return inv?.steps && inv.steps.length >= live.length ? inv.steps : live;
}

function InvestigationDetail({ id }: { id: number }) {
  const { data: inv, error } = useAsync(() => api.investigation(id), [id], 3000);
  const steps = useLiveSteps(inv);
  if (error) return <ErrorNote error={error} />;
  if (!inv) return <div className="text-ink-2">Loading…</div>;
  const r = inv.report;
  const running = inv.status === "running" || inv.status === "queued";

  return (
    <EvidenceProvider index={r?.evidence_index}>
      <div className="min-w-0 space-y-5">
        <section className="rounded-md border border-line bg-surface p-5">
          <div className="flex flex-wrap items-center gap-3 text-[13px] text-ink-2">
            <Status value={inv.status} />
            {running && <span className="flex items-center gap-2"><span className="live-dot" /> live</span>}
            <span>Incident <Link className="text-signal hover:underline" to={`/incidents/${inv.incident_id}`}>#{inv.incident_id}</Link></span>
            <span>agent: {inv.provider}</span>
            <span>{inv.tool_calls || steps.filter((s) => s.kind === "tool_call").length} tool calls</span>
            {r?.investigation_seconds != null && <span>finished in {duration(r.investigation_seconds)}</span>}
          </div>
          {r ? (
            <div className="mt-3 grid gap-5 md:grid-cols-[1fr_220px]">
              <div className="min-w-0">
                <h2 className="text-[22px] font-semibold leading-snug">
                  <span className="text-fault">{r.suspected_service}</span> is the most likely origin
                </h2>
                <p className="mt-1.5 max-w-[78ch] text-ink-2">{r.summary}</p>
                {r.code_location && (
                  <p className="mt-2 text-[13px]">Code location <span className="font-mono">{r.code_location.file}{r.code_location.line ? `:${r.code_location.line}` : ""}</span></p>
                )}
              </div>
              <div>
                <div className="text-[13px] text-ink-2">Confidence</div>
                <div className="mt-1 flex items-baseline gap-2"><span className="text-[26px] font-semibold">{Math.round(r.confidence * 100)}</span><span className="text-ink-2">/ 100, {r.confidence_label}</span></div>
                <div className="mt-1.5 grid grid-cols-10 gap-0.5" aria-hidden>
                  {Array.from({ length: 10 }, (_, i) => (
                    <span key={i} className={`h-2 rounded-sm ${i < Math.round(r.confidence * 10) ? "bg-ink" : "bg-line-2"}`} />
                  ))}
                </div>
                <div className="mt-2 text-[13px] text-ink-2">Category: <span className="text-ink">{human(r.fault_category)}</span></div>
              </div>
            </div>
          ) : inv.error ? <p className="mt-3 text-fault">{inv.error}</p> : <p className="mt-3 text-ink-2">Gathering evidence…</p>}
        </section>

        {r && (
          <div className="grid gap-5 xl:grid-cols-[1.35fr_1fr]">
            <Panel title="Evidence chain">
              <ol className="chain space-y-3">
                {r.evidence_chain.map((e, i) => (
                  <li key={i} style={{ ["--dot" as string]: `var(--color-ev-${e.ref.split(":")[0]}, var(--color-ink-3))` }}>
                    <EvidenceTag refId={e.ref} />
                    <p className="mt-1 leading-snug">{e.observation}</p>
                  </li>
                ))}
                {inv.patches?.map((p) => (
                  <li key={`p${p.id}`} style={{ ["--dot" as string]: p.status === "verified" || p.status === "approved" ? "var(--color-ok)" : "var(--color-fault)" }}>
                    <Link to={`/fixes/${p.id}`} className="font-medium text-signal hover:underline">Patch {p.iteration}: {p.files.join(", ")}</Link>
                    <p className="mt-1 leading-snug">
                      <Status value={p.status} />{" "}
                      <span className="text-ink-2">{p.verifications.at(-1)?.verdict_reason ?? "awaiting verification"}</span>
                    </p>
                  </li>
                ))}
              </ol>
            </Panel>
            <div className="space-y-5">
              <Panel title="Other explanations considered">
                <ul className="space-y-3">
                  {r.alternative_explanations.map((a, i) => (
                    <li key={i}>
                      <div className="font-medium">{a.service}</div>
                      <p className="text-[13px] text-ink-2">{a.explanation}</p>
                      <p className="text-[13px]"><span className="text-ink-2">Less likely because </span>{a.why_less_likely}</p>
                    </li>
                  ))}
                </ul>
              </Panel>
              <Panel title="Recommended next step"><p>{r.recommended_next_step}</p></Panel>
            </div>
          </div>
        )}

        <Panel title="Agent timeline" aside={<span className="text-[12.5px] text-ink-3">{steps.length} steps</span>} pad={false}>
          <ol className="divide-y divide-line-2">
            {steps.map((s) => <StepRow key={s.seq} step={s} />)}
            {!steps.length && <li className="px-4 py-3 text-ink-2">Waiting for the first step…</li>}
          </ol>
        </Panel>
      </div>
    </EvidenceProvider>
  );
}

const KIND_COLOR: Record<string, string> = {
  tool_call: "text-ev-trace", validation: "text-ev-localization", patch: "text-ev-commit",
  verification: "text-signal", thought: "text-ink-2", node: "text-ink",
};

function StepRow({ step }: { step: Step }) {
  const [open, setOpen] = useState(false);
  const rejected = /REJECTED|rejected|failed|crashed/.test(step.title);
  return (
    <li className="px-4 py-2">
      <button className="grid w-full grid-cols-[28px_100px_1fr_auto] items-baseline gap-3 text-left" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className="text-[12px] text-ink-3">{step.seq}</span>
        <span className={`text-[12.5px] font-medium ${KIND_COLOR[step.kind] ?? ""}`}>{human(step.kind)}</span>
        <span className={`min-w-0 truncate ${step.kind === "tool_call" ? "font-mono text-[12.5px]" : ""} ${rejected ? "text-fault" : ""}`}>{step.title}</span>
        <span className="text-[12px] text-ink-3">{time(step.created_at)}</span>
      </button>
      {open && (
        <pre className="scroll-thin mt-2 max-h-[360px] overflow-auto rounded border border-line bg-paper p-3 font-mono text-[11.5px] leading-relaxed">
          {JSON.stringify(step.detail, null, 2)}
        </pre>
      )}
    </li>
  );
}
