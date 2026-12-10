import { Link } from "react-router-dom";
import { Area, Bar, CartesianGrid, ComposedChart, Line, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, type IncidentBrief } from "../lib/api";
import { duration, pct, time } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { Empty, ErrorNote, Metric, Page, Panel, SeverityBadge, Status } from "../components/ui";

const STAGES = [
  { key: "open", label: "Detected" },
  { key: "investigating", label: "Investigating" },
  { key: "diagnosed", label: "Root cause found" },
  { key: "fix_verified", label: "Fix verified" },
  { key: "resolved", label: "Fix approved" },
];

function Lifecycle({ incident }: { incident: IncidentBrief }) {
  const reached = Math.max(0, STAGES.findIndex((s) => s.key === incident.status));
  return (
    <ol className="grid grid-cols-5 gap-1" aria-label="Incident lifecycle">
      {STAGES.map((s, i) => (
        <li key={s.key} className="min-w-0">
          <div className={`h-1.5 rounded-full ${i <= reached ? (reached >= 3 ? "bg-ok" : "bg-signal") : "bg-line-2"}`} />
          <div className={`mt-1.5 truncate text-[12.5px] ${i <= reached ? "font-medium text-ink" : "text-ink-3"}`}>{s.label}</div>
        </li>
      ))}
    </ol>
  );
}

export function OverviewPage() {
  const { data, error } = useAsync(() => api.overview(), [], 5000);
  const latest = data?.recent_incidents[0];
  const latestDetail = useAsync(() => (latest ? api.incident(latest.id) : Promise.resolve(undefined)), [latest?.id, latest?.status]);
  const report = latestDetail.data?.investigations[0]?.report;

  return (
    <Page title="Overview" lead="What broke, where it started, and whether a tested fix is ready.">
      <ErrorNote error={error} />
      {data && !latest && (
        <Empty title="No incidents yet">Run <code className="font-mono">make demo</code> to start the shop services, inject a failure and watch it flow through detection, investigation and verification.</Empty>
      )}
      {latest && (
        <section className="mb-5 rounded-md border border-line bg-surface">
          <div className="grid gap-5 p-5 lg:grid-cols-[1.25fr_1fr]">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2 text-[13px] text-ink-2">
                <SeverityBadge severity={latest.severity} />
                <span>Incident {latest.id}, started {time(latest.started_at)}</span>
              </div>
              <Link to={`/incidents/${latest.id}`} className="mt-2 block text-[22px] font-semibold leading-snug hover:text-signal">
                {latest.title}
              </Link>
              <div className="mt-4"><Lifecycle incident={latest} /></div>
            </div>
            <div className="min-w-0 border-line-2 lg:border-l lg:pl-5">
              {report ? (
                <>
                  <div className="text-[13px] text-ink-2">Most likely origin</div>
                  <div className="mt-0.5 flex items-baseline gap-2">
                    <span className="text-[22px] font-semibold text-fault">{report.suspected_service}</span>
                    <span className="text-ink-2">{report.fault_category.replaceAll("_", " ")}, {report.confidence_label} confidence</span>
                  </div>
                  <p className="mt-2 line-clamp-3 text-ink-2">{report.summary}</p>
                  <Link className="mt-2 inline-block font-medium text-signal hover:underline" to={`/investigations/${latestDetail.data!.investigations[0].id}`}>Open investigation</Link>
                </>
              ) : (
                <>
                  <div className="text-[13px] text-ink-2">Suspected services</div>
                  <div className="mt-1 text-[18px] font-semibold">{latest.affected_services.slice(0, 3).join(", ")}</div>
                  <p className="mt-2 text-ink-2">No investigation has run yet. Start one from the incident page.</p>
                </>
              )}
            </div>
          </div>
        </section>
      )}

      {data && (
        <>
          <div className="mb-5 grid grid-cols-2 divide-line-2 rounded-md border border-line bg-surface sm:grid-cols-3 lg:grid-cols-6 lg:divide-x">
            <Metric label="Incidents" value={data.totals.incidents} note={`${data.totals.open_incidents} not yet resolved`} />
            <Metric label="Active investigations" value={data.totals.active_investigations} />
            <Metric label="Anomaly detections" value={data.totals.anomalies} note={`${data.totals.services} services watched`} />
            <Metric label="Time to diagnosis" value={duration(data.mean_time_to_diagnosis_seconds)} note="incident start to report" />
            <Metric label="Time to approved fix" value={duration(data.mttr_seconds)} note={data.mttr_seconds == null ? "no fix approved yet" : "incident start to approval"} />
            <Metric label="Verified patches" value={data.totals.verified_patches}
              note={data.fix_acceptance_rate == null ? "no reviews recorded" : `${pct(data.fix_acceptance_rate, 0)} accepted by reviewers`} />
          </div>

          <div className="grid gap-5 xl:grid-cols-[1.6fr_1fr]">
            <Panel title="Traffic and errors" aside={<span className="text-[12.5px] text-ink-3">all services, per 5-second window</span>}>
              {data.traffic.length ? (
                <div className="h-[260px]">
                  <ResponsiveContainer>
                    <ComposedChart data={data.traffic} margin={{ top: 8, right: 8, left: -12, bottom: 0 }}>
                      <CartesianGrid stroke="#e6eaee" vertical={false} />
                      <XAxis dataKey="t" tickFormatter={time} tick={{ fontSize: 11, fill: "#7b8794" }} minTickGap={40} />
                      <YAxis yAxisId="r" tick={{ fontSize: 11, fill: "#7b8794" }} />
                      <YAxis yAxisId="a" orientation="right" hide />
                      <Tooltip labelFormatter={(v) => time(String(v))} contentStyle={{ fontSize: 12, borderColor: "#d5dbe1" }} />
                      <Bar yAxisId="a" dataKey="anomalies" name="Anomalous services" fill="#f3c6bd" barSize={6} />
                      <Area yAxisId="r" dataKey="requests" name="Requests" stroke="#2f49c8" fill="#e5e9fa" strokeWidth={1.5} />
                      <Line yAxisId="r" dataKey="errors" name="Errors" stroke="#d6452f" dot={false} strokeWidth={2} />
                    </ComposedChart>
                  </ResponsiveContainer>
                </div>
              ) : <Empty title="No telemetry ingested" />}
            </Panel>

            <Panel title="Model performance" aside={<Link to="/evaluation" className="text-[13px] font-medium text-signal hover:underline">Full evaluation</Link>}>
              {data.model.best_detector ? (
                <dl className="space-y-3">
                  <div className="flex justify-between gap-4"><dt className="text-ink-2">Incident detection ({data.model.best_detector.replaceAll("_", " ")})</dt>
                    <dd className="text-right font-medium">precision {pct(data.model.detection_precision)}, recall {pct(data.model.detection_recall)}</dd></div>
                  <div className="flex justify-between gap-4"><dt className="text-ink-2">{(data.model.primary_model ?? "graphsage").toUpperCase()} root cause in top 1</dt><dd className="font-medium">{pct(data.model.primary_top1 ?? data.model.graphsage_top1)}</dd></div>
                  <div className="flex justify-between gap-4"><dt className="text-ink-2">{(data.model.primary_model ?? "graphsage").toUpperCase()} root cause in top 3</dt><dd className="font-medium">{pct(data.model.primary_top3 ?? data.model.graphsage_top3)}</dd></div>
                  <div className="flex justify-between gap-4"><dt className="text-ink-2">Best non-learned baseline, top 1</dt><dd className="font-medium">{pct(data.model.best_heuristic_top1)}</dd></div>
                  <p className="border-t border-line-2 pt-3 text-[12.5px] text-ink-3">Held-out simulated topologies never seen in training. Live-system results are on the evaluation page.</p>
                </dl>
              ) : <Empty title="No experiment results">Run <code className="font-mono">make experiments</code>.</Empty>}
            </Panel>
          </div>

          <Panel className="mt-5" title="Recent incidents" pad={false}>
            {data.recent_incidents.length ? (
              <table className="w-full text-left">
                <thead className="text-[12.5px] text-ink-2">
                  <tr className="border-b border-line-2">
                    <th className="px-4 py-2 font-medium">Incident</th><th className="px-4 py-2 font-medium">Severity</th>
                    <th className="hidden px-4 py-2 font-medium md:table-cell">Affected</th><th className="px-4 py-2 font-medium">Status</th>
                    <th className="hidden px-4 py-2 font-medium sm:table-cell">Started</th>
                  </tr>
                </thead>
                <tbody>
                  {data.recent_incidents.map((i) => (
                    <tr key={i.id} className="border-b border-line-2 last:border-0 hover:bg-paper/60">
                      <td className="px-4 py-2.5"><Link to={`/incidents/${i.id}`} className="font-medium hover:text-signal">#{i.id} {i.title}</Link></td>
                      <td className="px-4 py-2.5"><SeverityBadge severity={i.severity} /></td>
                      <td className="hidden px-4 py-2.5 text-ink-2 md:table-cell">{i.affected_services.slice(0, 4).join(", ")}</td>
                      <td className="px-4 py-2.5"><Status value={i.status} /></td>
                      <td className="hidden px-4 py-2.5 text-ink-2 sm:table-cell">{time(i.started_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : <div className="p-4"><Empty title="No incidents" /></div>}
          </Panel>
        </>
      )}
    </Page>
  );
}
