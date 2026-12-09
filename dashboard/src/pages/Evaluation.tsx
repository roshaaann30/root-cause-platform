import { useState } from "react";
import { Bar, BarChart, CartesianGrid, ErrorBar, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../lib/api";
import { duration, human, pct } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { Empty, ErrorNote, Page, Panel } from "../components/ui";

const NICE: Record<string, string> = {
  random: "Random", max_error_rate: "Max error rate", max_latency: "Max p95 latency", zscore_sum: "Z-score sum",
  graph_deepest_anomalous: "Graph: deepest anomalous", graph_pagerank: "Graph: PageRank", isolation_forest: "Isolation Forest",
  graphsage: "GraphSAGE", gat: "GAT", mlp: "MLP (no graph)",
};
const val = (m: any) => (typeof m === "number" ? m : m?.mean);
const sd = (m: any) => (typeof m === "number" ? 0 : m?.std ?? 0);

export function EvaluationPage() {
  const { data, error } = useAsync(() => api.evaluation(), []);
  const [split, setSplit] = useState<"test" | "test_ood_large">("test");
  const off = data?.offline;
  return (
    <Page title="Model evaluation"
      lead="Measured on labelled failure injections. Simulated test topologies are disjoint from training topologies. Live results come from real faults injected into the running shop services.">
      <ErrorNote error={error} />
      {data && !off && <Empty title="No experiment results">Run <code className="font-mono">make experiments</code>.</Empty>}
      {off && (
        <div className="space-y-5">
          <Targets off={off} live={data?.live} />
          <Panel title="Root-cause localization" aside={
            <div className="flex gap-1 text-[12.5px]" role="tablist">
              {(["test", "test_ood_large"] as const).map((s) => (
                <button key={s} role="tab" aria-selected={split === s} onClick={() => setSplit(s)}
                  className={`rounded px-2 py-0.5 ${split === s ? "bg-ink text-white" : "text-ink-2 hover:bg-paper"}`}>
                  {s === "test" ? `Test (${off.dataset.mean_nodes.test.toFixed(0)} services avg)` : `Larger graphs (${off.dataset.mean_nodes.test_ood_large.toFixed(0)} avg)`}
                </button>
              ))}
            </div>}>
            <LocalizationChart off={off} split={split} />
            <p className="mt-2 text-[12.5px] text-ink-3">
              Share of {off.dataset.fault_episodes[split]} fault episodes where the true origin is ranked first, in the top 3 or top 5. Learned models: mean of {off.localization.methods.graphsage.seeds.length} seeds, error bars show one standard deviation.
            </p>
          </Panel>
          <div className="grid gap-5 xl:grid-cols-2">
            <Panel title="Top-1 accuracy by fault type"><FaultTypeTable off={off} /></Panel>
            <Panel title="Ablations (GraphSAGE, top-1)"><Ablations off={off} /></Panel>
          </div>
          <Panel title="Incident detection" pad={false}><DetectionTable off={off} /></Panel>
          <div className="grid gap-5 xl:grid-cols-[1fr_1.2fr]">
            <Panel title={`Window confusion matrix (${human(off.best_detector)})`}><Confusion m={off.detection[off.best_detector].test.window} /></Panel>
            <Panel title="Detection plus localization, end to end">
              <EndToEnd off={off} />
            </Panel>
          </div>
          {data?.live ? <LiveTable live={data.live} /> : (
            <Panel title="Live system"><p className="text-ink-2">No live benchmark yet. Run <code className="font-mono">make live-benchmark</code> to inject every scenario into the running services.</p></Panel>
          )}
          <p className="text-[12.5px] text-ink-3">Generated {off.generated_at}, dataset {off.dataset.config_hash}, {duration(off.runtime_seconds)} of compute. Raw numbers: ml/experiments/results/summary.json.</p>
        </div>
      )}
    </Page>
  );
}

function Targets({ off, live }: { off: any; live?: any }) {
  const det = off.detection[off.best_detector].test.event;
  const g = off.localization.methods.graphsage.test;
  const rows: [string, string, string, boolean | null][] = [
    ["Top-3 fault localization (simulated test)", "at least 80%", pct(val(g.top3)), val(g.top3) >= 0.8],
    ["Anomaly detection precision (incident level)", "at least 0.85", det.precision.toFixed(3), det.precision >= 0.85],
    ["Anomaly detection recall (incident level)", "at least 0.85", det.recall.toFixed(3), det.recall >= 0.85],
  ];
  if (live?.summary) {
    rows.push(["Top-3 localization on the live system", "at least 80%", pct(live.summary.graphsage_top3), live.summary.graphsage_top3 >= 0.8]);
    rows.push(["Automated test pass rate of generated patches", "measure", `${live.summary.patches_verified} of ${live.summary.patches_proposed} candidates`, null]);
    rows.push(["Investigation latency", "under 15 min", duration(live.summary.max_investigation_seconds) + " max", live.summary.max_investigation_seconds < 900]);
  }
  rows.push(["Human fix acceptance rate", "at least 70%", "not measured: needs human reviewers", null]);
  return (
    <Panel title="Research targets" pad={false}>
      <table className="w-full text-left text-[13.5px]">
        <thead className="text-[12.5px] text-ink-2"><tr className="border-b border-line-2">
          <th className="px-4 py-2 font-medium">Metric</th><th className="px-4 py-2 font-medium">Target</th><th className="px-4 py-2 font-medium">Measured</th><th className="px-4 py-2 font-medium">Met</th></tr></thead>
        <tbody>{rows.map(([m, t, v, ok]) => (
          <tr key={m} className="border-b border-line-2 last:border-0">
            <td className="px-4 py-2">{m}</td><td className="px-4 py-2 text-ink-2">{t}</td><td className="px-4 py-2 font-medium">{v}</td>
            <td className={`px-4 py-2 font-medium ${ok === true ? "text-ok" : ok === false ? "text-fault" : "text-ink-3"}`}>{ok === true ? "yes" : ok === false ? "no" : "–"}</td>
          </tr>))}
        </tbody>
      </table>
    </Panel>
  );
}

function LocalizationChart({ off, split }: { off: any; split: string }) {
  const rows = Object.entries(off.localization.methods).map(([k, m]: [string, any]) => ({
    name: NICE[k] ?? k, learned: m.kind === "learned",
    top1: val(m[split].top1) * 100, top3: val(m[split].top3) * 100, top5: val(m[split].top5) * 100,
    e1: sd(m[split].top1) * 100, e3: sd(m[split].top3) * 100, e5: sd(m[split].top5) * 100,
  })).sort((a, b) => a.top1 - b.top1);
  return (
    <div className="h-[330px]">
      <ResponsiveContainer>
        <BarChart data={rows} margin={{ top: 8, right: 8, left: -10, bottom: 40 }}>
          <CartesianGrid stroke="#e6eaee" vertical={false} />
          <XAxis dataKey="name" tick={{ fontSize: 11, fill: "#4a5866" }} interval={0} angle={-25} textAnchor="end" height={60} />
          <YAxis domain={[0, 100]} unit="%" tick={{ fontSize: 11, fill: "#7b8794" }} />
          <Tooltip formatter={(v) => `${Number(v).toFixed(1)}%`} contentStyle={{ fontSize: 12, borderColor: "#d5dbe1" }} />
          <Legend wrapperStyle={{ fontSize: 12 }} verticalAlign="top" height={28} />
          <Bar dataKey="top1" name="Top 1" fill="#18222e"><ErrorBar dataKey="e1" width={3} stroke="#7b8794" /></Bar>
          <Bar dataKey="top3" name="Top 3" fill="#2f49c8"><ErrorBar dataKey="e3" width={3} stroke="#7b8794" /></Bar>
          <Bar dataKey="top5" name="Top 5" fill="#a9b7ee"><ErrorBar dataKey="e5" width={3} stroke="#7b8794" /></Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

function FaultTypeTable({ off }: { off: any }) {
  const methods = ["graph_deepest_anomalous", "graph_pagerank", "zscore_sum", "graphsage", "gat", "mlp"].filter((m) => off.localization.breakdowns[m]);
  const types = Object.keys(off.localization.breakdowns.graphsage.fault_type);
  const shade = (v: number) => `color-mix(in srgb, #23845a ${Math.round(v * 70)}%, #fbe9e5)`;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[12.5px]">
        <thead><tr className="text-ink-2"><th className="py-1 pr-2 text-left font-medium">Fault type</th>
          {methods.map((m) => <th key={m} className="px-1 py-1 text-center font-medium">{(NICE[m] ?? m).replace("Graph: ", "")}</th>)}</tr></thead>
        <tbody>{types.map((t) => (
          <tr key={t}><td className="py-0.5 pr-2">{human(t)}</td>
            {methods.map((m) => {
              const v = off.localization.breakdowns[m].fault_type[t]?.top1 ?? 0;
              return <td key={m} className="px-0.5 py-0.5"><div className="rounded-sm py-1 text-center font-medium" style={{ background: shade(v), color: v > 0.6 ? "white" : "#18222e" }}>{Math.round(v * 100)}</div></td>;
            })}
          </tr>))}
        </tbody>
      </table>
      <p className="mt-2 text-[12px] text-ink-3">Percent of episodes where the true origin ranks first (learned models: seed 0).</p>
    </div>
  );
}

function Ablations({ off }: { off: any }) {
  const rows = Object.entries(off.ablations ?? {}).map(([k, v]: [string, any]) => ({ name: human(k), top1: v.top1.mean * 100, err: v.top1.std * 100 }));
  if (!rows.length) return <p className="text-ink-2">Ablations were skipped in this run.</p>;
  return (
    <div className="h-[300px]">
      <ResponsiveContainer>
        <BarChart data={rows} layout="vertical" margin={{ top: 0, right: 16, left: 40, bottom: 0 }}>
          <CartesianGrid stroke="#e6eaee" horizontal={false} />
          <XAxis type="number" domain={[50, 100]} unit="%" tick={{ fontSize: 11, fill: "#7b8794" }} />
          <YAxis type="category" dataKey="name" width={170} tick={{ fontSize: 11.5, fill: "#18222e" }} />
          <Tooltip formatter={(v) => `${Number(v).toFixed(1)}%`} contentStyle={{ fontSize: 12 }} />
          <Bar dataKey="top1" name="Top 1" fill="#2f49c8" barSize={14}><ErrorBar dataKey="err" width={3} stroke="#18222e" direction="x" /></Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

function DetectionTable({ off }: { off: any }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-[13px]">
        <thead className="text-[12.5px] text-ink-2"><tr className="border-b border-line-2">
          <th className="px-4 py-2 font-medium">Detector</th><th className="px-4 py-2 font-medium">Threshold</th>
          <th className="px-4 py-2 font-medium">Incident precision</th><th className="px-4 py-2 font-medium">Incident recall</th><th className="px-4 py-2 font-medium">F1</th>
          <th className="px-4 py-2 font-medium">Delay</th><th className="px-4 py-2 font-medium">Window P / R</th><th className="px-4 py-2 font-medium">Weakest fault type</th></tr></thead>
        <tbody>{Object.entries(off.detection).map(([k, d]: [string, any]) => {
          const e = d.test.event;
          const worst = Object.entries(e.recall_by_fault_type as Record<string, number>).sort((a, b) => a[1] - b[1])[0];
          return (
            <tr key={k} className={`border-b border-line-2 last:border-0 ${k === off.best_detector ? "bg-signal-soft/50" : ""}`}>
              <td className="px-4 py-2 font-medium">{human(k)}{k === off.best_detector && <span className="ml-1.5 text-[12px] text-signal">selected</span>}</td>
              <td className="px-4 py-2 text-ink-2">{d.threshold.toFixed(2)}, {d.min_consecutive} window{d.min_consecutive > 1 ? "s" : ""}</td>
              <td className="px-4 py-2">{e.precision.toFixed(3)}</td><td className="px-4 py-2">{e.recall.toFixed(3)}</td><td className="px-4 py-2 font-medium">{e.f1.toFixed(3)}</td>
              <td className="px-4 py-2 text-ink-2">{e.mean_delay_windows?.toFixed(1)} windows</td>
              <td className="px-4 py-2 text-ink-2">{d.test.window.precision.toFixed(2)} / {d.test.window.recall.toFixed(2)}</td>
              <td className="px-4 py-2 text-ink-2">{human(worst[0])} ({pct(worst[1], 0)})</td>
            </tr>);
        })}</tbody>
      </table>
      <p className="px-4 pb-3 pt-1 text-[12px] text-ink-3">Thresholds tuned on the validation split for incident-level F1, then frozen. An incident counts as detected if an alarm opens within 6 windows (30 s) of onset.</p>
    </div>
  );
}

function Confusion({ m }: { m: any }) {
  const cell = (label: string, v: number, good: boolean) => (
    <div className={`rounded-md p-3 ${good ? "bg-ok-soft" : "bg-fault-soft"}`}>
      <div className="text-[12.5px] text-ink-2">{label}</div><div className="text-[20px] font-semibold">{v.toLocaleString()}</div>
    </div>);
  return (
    <div>
      <div className="grid grid-cols-[auto_1fr_1fr] items-center gap-2 text-[13px]">
        <span /><span className="text-center text-ink-2">Alarm</span><span className="text-center text-ink-2">No alarm</span>
        <span className="text-ink-2">Faulty window</span>{cell("true positive", m.tp, true)}{cell("false negative", m.fn, false)}
        <span className="text-ink-2">Healthy window</span>{cell("false positive", m.fp, false)}{cell("true negative", m.tn, true)}
      </div>
      <p className="mt-2 text-[12px] text-ink-3">Every window after onset counts as faulty, so slow faults (memory leaks) and the two-window confirmation rule lower window recall even when the incident itself is caught.</p>
    </div>
  );
}

function EndToEnd({ off }: { off: any }) {
  return (
    <div>
      <table className="w-full text-left text-[13px]">
        <thead className="text-ink-2"><tr><th className="py-1 font-medium">Model</th><th className="py-1 font-medium">Missed incidents</th><th className="py-1 font-medium">Top 1</th><th className="py-1 font-medium">Top 3</th></tr></thead>
        <tbody>{Object.entries(off.end_to_end).map(([k, r]: [string, any]) => (
          <tr key={k}><td className="py-1 font-medium">{NICE[k]}</td><td className="py-1">{r.missed_incidents} of {r.n}</td><td className="py-1">{pct(r.top1)}</td><td className="py-1">{pct(r.top3)}</td></tr>))}
        </tbody>
      </table>
      <p className="mt-2 text-[12px] text-ink-3">Onset taken from the selected detector instead of the label. Missed incidents count as localization failures.</p>
    </div>
  );
}

function LiveTable({ live }: { live: any }) {
  return (
    <Panel title={`Live system: ${live.runs.length} injected faults`} pad={false}>
      <div className="overflow-x-auto">
        <table className="w-full text-left text-[13px]">
          <thead className="text-[12.5px] text-ink-2"><tr className="border-b border-line-2">
            <th className="px-4 py-2 font-medium">Scenario</th><th className="px-4 py-2 font-medium">True origin</th><th className="px-4 py-2 font-medium">Detected</th>
            <th className="px-4 py-2 font-medium">GraphSAGE rank</th><th className="px-4 py-2 font-medium">Deepest-anomalous rank</th>
            <th className="px-4 py-2 font-medium">Agent verdict</th><th className="px-4 py-2 font-medium">Patch</th><th className="px-4 py-2 font-medium">Time</th></tr></thead>
          <tbody>{live.runs.map((r: any, i: number) => (
            <tr key={i} className="border-b border-line-2 last:border-0">
              <td className="px-4 py-2 font-mono text-[12.5px]">{r.scenario}</td><td className="px-4 py-2">{r.root_cause}</td>
              <td className={`px-4 py-2 ${r.detected ? "text-ok" : "text-fault"}`}>{r.detected ? "yes" : "no"}</td>
              <td className="px-4 py-2">{r.ranks?.graphsage ?? "–"}</td><td className="px-4 py-2">{r.ranks?.graph_deepest_anomalous ?? "–"}</td>
              <td className={`px-4 py-2 ${r.agent_correct ? "text-ok" : "text-fault"}`}>{r.agent_suspect ?? "–"}</td>
              <td className="px-4 py-2">{r.patch_status ?? "not applicable"}</td>
              <td className="px-4 py-2 text-ink-2">{duration(r.investigation_seconds)}</td>
            </tr>))}
          </tbody>
        </table>
      </div>
      {live.summary && <p className="px-4 py-2 text-[12.5px] text-ink-2">
        Detected {live.summary.detected} of {live.runs.length}; GraphSAGE top 1 {pct(live.summary.graphsage_top1)}, top 3 {pct(live.summary.graphsage_top3)}; agent identified the origin in {live.summary.agent_correct} of {live.summary.investigated} investigations.
      </p>}
    </Panel>
  );
}
