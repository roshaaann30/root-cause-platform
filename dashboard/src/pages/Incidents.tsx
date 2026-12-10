import { useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, canReview, type IncidentDetail } from "../lib/api";
import { useAuth } from "../lib/auth";
import { dateTime, ms, pct, shortSha, time } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { EvidenceProvider, EvidenceTag } from "../components/Evidence";
import { Bar, Button, Empty, ErrorNote, Page, Panel, SeverityBadge, Status } from "../components/ui";

const PALETTE = ["#d6452f", "#2f49c8", "#23845a", "#b7801a", "#6a4fb3", "#1f7a8c", "#5b6670", "#b7581a"];

export function IncidentsPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const list = useAsync(() => api.incidents(), [], 5000);
  const selected = id ? Number(id) : list.data?.[0]?.id;
  const [filter, setFilter] = useState("all");
  const shown = (list.data ?? []).filter((i) => filter === "all" || i.severity === filter || i.status === filter);

  return (
    <Page title="Incidents" lead="Detected incidents with their timeline, anomalies, deployments and suspected origin.">
      <ErrorNote error={list.error} />
      <div className="grid gap-5 lg:grid-cols-[320px_1fr]">
        <div className="min-w-0">
          <label className="mb-2 flex items-center gap-2 text-[13px] text-ink-2">
            Show
            <select value={filter} onChange={(e) => setFilter(e.target.value)} className="rounded border border-line bg-surface px-2 py-1 text-ink">
              <option value="all">all incidents</option>
              <option value="critical">critical</option>
              <option value="high">high</option>
              <option value="open">open</option>
              <option value="fix_verified">fix verified</option>
              <option value="resolved">resolved</option>
            </select>
          </label>
          <ul className="space-y-1.5" aria-label="Incident list">
            {shown.map((i) => (
              <li key={i.id}>
                <button onClick={() => navigate(`/incidents/${i.id}`)}
                  className={`w-full rounded-md border px-3 py-2.5 text-left transition-colors ${
                    i.id === selected ? "border-signal bg-signal-soft" : "border-line bg-surface hover:border-ink-3"}`}>
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13px] text-ink-2">#{i.id} at {time(i.started_at)}</span>
                    <SeverityBadge severity={i.severity} />
                  </div>
                  <div className="mt-1 font-medium leading-snug">{i.title}</div>
                  <div className="mt-1"><Status value={i.status} /></div>
                </button>
              </li>
            ))}
            {list.data && !shown.length && <Empty title="No matching incidents" />}
          </ul>
        </div>
        <div className="min-w-0">{selected ? <IncidentDetailView id={selected} /> : list.data && <Empty title="No incidents detected yet" />}</div>
      </div>
    </Page>
  );
}

function IncidentDetailView({ id }: { id: number }) {
  const { data, error, reload } = useAsync(() => api.incident(id), [id], 4000);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string>();
  const { user } = useAuth();
  const [showLabel, setShowLabel] = useState(false);
  const [metric, setMetric] = useState<"error_rate" | "p95_ms" | "requests">("error_rate");
  const navigate = useNavigate();

  if (error) return <ErrorNote error={error} />;
  if (!data) return <div className="text-ink-2">Loading incident…</div>;

  const start = async () => {
    setBusy(true);
    setActionError(undefined);
    try {
      const r = await api.investigate(id);
      navigate(`/investigations/${r.investigation_id}`);
    } catch (e) {
      setActionError((e as Error).message);
    } finally {
      setBusy(false);
      reload();
    }
  };
  const latestInv = data.investigations[0];

  return (
    <EvidenceProvider>
      <div className="space-y-5">
        <section className="rounded-md border border-line bg-surface p-5">
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2 text-[13px] text-ink-2">
                <SeverityBadge severity={data.severity} /><Status value={data.status} />
                <span>started {dateTime(data.started_at)}, detected {time(data.detected_at)}</span>
              </div>
              <h2 className="mt-2 text-[21px] font-semibold leading-snug">{data.title}</h2>
              <p className="mt-1 text-ink-2">Detectors that fired: {data.detectors.map((d) => d.replaceAll("_", " ")).join(", ") || "–"}</p>
            </div>
            <div className="flex gap-2">
              {latestInv && <Button variant="secondary" onClick={() => navigate(`/investigations/${latestInv.id}`)}>Open investigation</Button>}
              <Button onClick={start}
                disabled={busy || !canReview(user) || ["queued", "running", "retrying"].includes(latestInv?.status ?? "")}
                title={canReview(user) ? undefined : "Requires the reviewer or admin role"}>
                {latestInv ? "Investigate again" : "Investigate"}
              </Button>
            </div>
            {actionError && <p role="alert" className="w-full text-[13px] text-fault">{actionError}</p>}
          </div>
        </section>

        <Panel title="Timeline" aside={
          <div className="flex gap-1 text-[12.5px]" role="tablist">
            {(["error_rate", "p95_ms", "requests"] as const).map((m) => (
              <button key={m} role="tab" aria-selected={metric === m} onClick={() => setMetric(m)}
                className={`rounded px-2 py-0.5 ${metric === m ? "bg-ink text-white" : "text-ink-2 hover:bg-paper"}`}>
                {m === "error_rate" ? "Error rate" : m === "p95_ms" ? "p95 latency" : "Requests"}
              </button>
            ))}
          </div>}>
          <TimelineChart data={data} metric={metric} />
        </Panel>

        <div className="grid gap-5 xl:grid-cols-2">
          <Panel title="Suspected origin" aside={<span className="text-[12.5px] text-ink-3">fault probability from {(data.primary_localization_method ?? "mlp").toUpperCase()}</span>}>
            <Ranking data={data} />
          </Panel>
          <Panel title="Changes before the incident">
            {data.deployments.length ? (
              <ul className="space-y-2">
                {data.deployments.map((d, i) => (
                  <li key={i} className="flex flex-wrap items-center justify-between gap-2">
                    <span><span className="font-medium">{d.service}</span> <span className="text-ink-2">deployed at {time(d.deployed_at)}</span></span>
                    <EvidenceTag refId={`commit:${d.commit}`} title={shortSha(d.commit)} />
                  </li>
                ))}
              </ul>
            ) : <p className="text-ink-2">No service changed its running commit in the 30 minutes before the incident.</p>}
            <div className="mt-4 border-t border-line-2 pt-3">
              <button className="text-[13px] font-medium text-signal hover:underline" onClick={() => setShowLabel((v) => !v)}>
                {showLabel ? "Hide" : "Show"} the injected fault (evaluation only)
              </button>
              {showLabel && (data.evaluation_label ? (
                <p className="mt-1 text-[13px] text-ink-2">
                  Scenario <span className="font-mono">{data.evaluation_label.scenario}</span>: {data.evaluation_label.fault_type.replaceAll("_", " ")} in{" "}
                  <span className="font-semibold text-ink">{data.evaluation_label.root_cause}</span>. The agent never sees this label.
                </p>
              ) : <p className="mt-1 text-[13px] text-ink-2">No injected fault is linked to this incident.</p>)}
            </div>
          </Panel>
        </div>

        <Panel title={`Anomalies (${data.anomalies.length})`} pad={false}>
          <div className="scroll-thin max-h-[320px] overflow-y-auto">
            <table className="w-full text-left text-[13px]">
              <thead className="sticky top-0 bg-surface text-ink-2">
                <tr className="border-b border-line-2">
                  <th className="px-4 py-2 font-medium">Window</th><th className="px-4 py-2 font-medium">Service</th>
                  <th className="px-4 py-2 font-medium">Detector</th><th className="px-4 py-2 font-medium">Observed</th>
                  <th className="px-4 py-2 font-medium">Baseline</th><th className="px-4 py-2 font-medium text-right">Score</th>
                </tr>
              </thead>
              <tbody>
                {data.anomalies.map((a) => {
                  const fmt = (v: number | null) => (v == null ? "–" : a.metric.startsWith("err") ? pct(v) : ms(v));
                  return (
                    <tr key={a.id} className="border-b border-line-2 last:border-0">
                      <td className="px-4 py-1.5 text-ink-2">{time(a.window_start)}</td>
                      <td className="px-4 py-1.5 font-medium">{a.service}</td>
                      <td className="px-4 py-1.5">{a.detector.replaceAll("_", " ")}</td>
                      <td className="px-4 py-1.5">{fmt(a.observed)}</td>
                      <td className="px-4 py-1.5 text-ink-2">{fmt(a.baseline)}</td>
                      <td className="px-4 py-1.5 text-right">{a.score.toFixed(2)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </Panel>

        <LogsPanel incidentId={id} />
      </div>
    </EvidenceProvider>
  );
}

function TimelineChart({ data, metric }: { data: IncidentDetail; metric: "error_rate" | "p95_ms" | "requests" }) {
  const { rows, services } = useMemo(() => {
    const byT = new Map<string, Record<string, any>>();
    const services = Object.keys(data.series);
    for (const svc of services) {
      for (const p of data.series[svc]) {
        const row = byT.get(p.t) ?? { t: p.t };
        row[svc] = metric === "error_rate" ? p.error_rate * 100 : p[metric];
        byT.set(p.t, row);
      }
    }
    return { rows: [...byT.values()].sort((a, b) => a.t.localeCompare(b.t)), services };
  }, [data, metric]);
  const ordered = [...services].sort((a, b) => (data.affected_services.indexOf(a) + 1 || 99) - (data.affected_services.indexOf(b) + 1 || 99));
  return (
    <div className="h-[280px]">
      <ResponsiveContainer>
        <LineChart data={rows} margin={{ top: 8, right: 12, left: -8, bottom: 0 }}>
          <CartesianGrid stroke="#e6eaee" vertical={false} />
          <XAxis dataKey="t" tickFormatter={time} tick={{ fontSize: 11, fill: "#7b8794" }} minTickGap={40} />
          <YAxis tick={{ fontSize: 11, fill: "#7b8794" }} unit={metric === "error_rate" ? "%" : metric === "p95_ms" ? "ms" : ""} />
          <Tooltip labelFormatter={(v) => time(String(v))} formatter={(v) => Number(v).toFixed(metric === "requests" ? 0 : 1)}
            contentStyle={{ fontSize: 12, borderColor: "#d5dbe1" }} />
          <ReferenceLine x={rows.find((r) => r.t >= data.started_at)?.t} stroke="#18222e" strokeDasharray="4 3"
            label={{ value: "onset", position: "insideTopLeft", fontSize: 11, fill: "#4a5866" }} />
          {data.deployments.map((d, i) => {
            const at = rows.find((r) => r.t >= d.deployed_at.slice(0, 19))?.t;
            return at ? <ReferenceLine key={i} x={at} stroke="#b7581a" label={{ value: `deploy ${d.service}`, position: "insideBottomLeft", fontSize: 11, fill: "#b7581a" }} /> : null;
          })}
          {ordered.map((s, i) => (
            <Line key={s} dataKey={s} stroke={PALETTE[i % PALETTE.length]} dot={false} strokeWidth={data.affected_services[0] === s ? 2.5 : 1.5} isAnimationActive={false} />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function Ranking({ data }: { data: IncidentDetail }) {
  const primaryKey = data.primary_localization_method ?? "mlp";
  const primary = data.localization[primaryKey] ?? Object.values(data.localization)[0];
  if (!primary) return <p className="text-ink-2">Localization has not run for this incident.</p>;
  const others = Object.entries(data.localization).filter(([k]) => k !== primaryKey);
  return (
    <div>
      <ol className="space-y-2">
        {primary.slice(0, 5).map((r, i) => (
          <li key={r.service} className="grid grid-cols-[22px_120px_1fr_52px] items-center gap-2">
            <span className="text-ink-3">{i + 1}</span>
            <span className={`truncate font-medium ${i === 0 ? "text-fault" : ""}`}>{r.service}</span>
            <Bar value={r.score} tone={i === 0 ? "fault" : "signal"} />
            <span className="text-right text-[13px]">{pct(r.score, 0)}</span>
          </li>
        ))}
      </ol>
      {others.length > 0 && (
        <p className="mt-3 border-t border-line-2 pt-3 text-[13px] text-ink-2">
          Other methods rank first:{" "}
          {others.map(([m, r], i) => (
            <span key={m}>{i > 0 && "; "}{m.replace("graph_", "").replaceAll("_", " ")} <span className="font-medium text-ink">{r[0]?.service}</span></span>
          ))}
        </p>
      )}
    </div>
  );
}

function LogsPanel({ incidentId }: { incidentId: number }) {
  const [service, setService] = useState("");
  const [level, setLevel] = useState("ERROR");
  const logs = useAsync(() => api.logs(incidentId, { ...(service && { service }), ...(level && { level }), limit: "60" }), [incidentId, service, level]);
  return (
    <Panel title="Logs around the incident" aside={
      <div className="flex gap-2 text-[13px]">
        <select aria-label="Level" value={level} onChange={(e) => setLevel(e.target.value)} className="rounded border border-line bg-surface px-1.5 py-0.5">
          <option value="ERROR">errors</option><option value="WARNING">warnings</option><option value="INFO">info</option><option value="">all levels</option>
        </select>
        <input aria-label="Service" placeholder="service" value={service} onChange={(e) => setService(e.target.value)}
          className="w-28 rounded border border-line bg-surface px-1.5 py-0.5" />
      </div>} pad={false}>
      <ul className="scroll-thin max-h-[320px] divide-y divide-line-2 overflow-y-auto">
        {(logs.data ?? []).map((l) => (
          <li key={l.id} className="grid grid-cols-[88px_86px_1fr_auto] items-start gap-3 px-4 py-1.5 text-[13px]">
            <span className="text-ink-3">{time(l.ts)}</span>
            <span className="truncate font-medium">{l.service}</span>
            <span className={`min-w-0 truncate ${l.level === "ERROR" ? "text-fault" : ""}`} title={l.message}>{l.message}</span>
            <EvidenceTag refId={l.ref} />
          </li>
        ))}
        {logs.data && !logs.data.length && <li className="px-4 py-3 text-ink-2">No matching log lines.</li>}
      </ul>
      <div className="border-t border-line-2 px-4 py-2 text-[12.5px] text-ink-3">Select a log reference to see the full record and its trace. <Link className="text-signal" to="/graph">See the service graph</Link></div>
    </Panel>
  );
}
