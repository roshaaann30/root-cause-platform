import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { Background, Controls, Handle, MarkerType, Position, ReactFlow, type Edge, type Node, type NodeProps } from "@xyflow/react";
import { api, type GraphData } from "../lib/api";
import { ms, pct } from "../lib/format";
import { useAsync } from "../lib/hooks";
import { Empty, ErrorNote, Page, Panel } from "../components/ui";

type SvcData = { name: string; kind: string; p: number | null; health: GraphData["nodes"][number]["health"]; top: boolean };

function heat(p: number | null): string {
  if (p == null) return "#d5dbe1";
  if (p > 0.5) return "#d6452f";
  if (p > 0.15) return "#e08a3a";
  if (p > 0.03) return "#c9a64a";
  return "#9fb0c2";
}

function ServiceNode({ data }: NodeProps<Node<SvcData>>) {
  const err = data.health?.error_rate ?? 0;
  return (
    <div className={`w-[188px] rounded-md border-2 bg-white px-3 py-2 shadow-[0_1px_0_rgba(24,34,46,0.06)] ${data.kind === "database" ? "rounded-[14px]" : ""}`}
      style={{ borderColor: heat(data.p) }}>
      <Handle type="target" position={Position.Left} style={{ background: "#7b8794" }} />
      <div className="flex items-center justify-between gap-2">
        <span className="truncate font-semibold">{data.name}</span>
        <span className="text-[11px] text-ink-3">{data.kind}</span>
      </div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-line-2">
        <div className="h-full" style={{ width: `${(data.p ?? 0) * 100}%`, background: heat(data.p) }} />
      </div>
      <div className="mt-1 flex justify-between text-[11.5px] text-ink-2">
        <span>fault p {data.p == null ? "–" : pct(data.p, 0)}</span>
        <span className={err > 0.02 ? "font-semibold text-fault" : ""}>err {pct(err)}</span>
        <span>p95 {ms(data.health?.p95_ms)}</span>
      </div>
      <Handle type="source" position={Position.Right} style={{ background: "#7b8794" }} />
    </div>
  );
}

const nodeTypes = { svc: ServiceNode };

function layout(g: GraphData): { nodes: Node<SvcData>[]; edges: Edge[] } {
  const depth = new Map<string, number>(g.nodes.map((n) => [n.id, 0]));
  for (let i = 0; i < g.nodes.length; i++) {
    for (const e of g.edges) depth.set(e.target, Math.max(depth.get(e.target) ?? 0, (depth.get(e.source) ?? 0) + 1));
  }
  const cols = new Map<number, string[]>();
  for (const n of g.nodes) cols.set(depth.get(n.id)!, [...(cols.get(depth.get(n.id)!) ?? []), n.id]);
  const top = [...g.nodes].sort((a, b) => (b.fault_probability ?? 0) - (a.fault_probability ?? 0))[0]?.id;
  const nodes: Node<SvcData>[] = g.nodes.map((n) => {
    const d = depth.get(n.id)!;
    const col = cols.get(d)!;
    const idx = col.indexOf(n.id);
    return {
      id: n.id, type: "svc",
      position: { x: d * 250, y: (idx - (col.length - 1) / 2) * 140 },
      data: { name: n.id, kind: n.kind, p: n.fault_probability, health: n.health, top: n.id === top },
    };
  });
  const edges: Edge[] = g.edges.map((e) => {
    const bad = e.errors > 0;
    const color = bad ? "#d6452f" : "#9fb0c2";
    return {
      id: `${e.source}->${e.target}`, source: e.source, target: e.target, animated: bad,
      label: e.calls ? `${e.calls} calls${bad ? `, ${e.errors} failed` : ""}` : undefined,
      labelStyle: { fontSize: 11, fill: bad ? "#d6452f" : "#4a5866" },
      labelBgStyle: { fill: "#edf0f2" },
      style: { stroke: color, strokeWidth: bad ? 2 : 1.25 },
      markerEnd: { type: MarkerType.ArrowClosed, color },
    };
  });
  return { nodes, edges };
}

export function GraphPage() {
  const [params, setParams] = useSearchParams();
  const incidentParam = params.get("incident");
  const incidents = useAsync(() => api.incidents(), []);
  const g = useAsync(() => api.graph(incidentParam ? Number(incidentParam) : undefined), [incidentParam], 6000);
  const flow = useMemo(() => (g.data ? layout(g.data) : null), [g.data]);
  const ranked = [...(g.data?.nodes ?? [])].filter((n) => n.fault_probability != null).sort((a, b) => b.fault_probability! - a.fault_probability!);

  return (
    <Page title="Service graph" lead="Call dependencies observed in traces. Edges turn red where calls failed during the incident; borders show the model's fault probability."
      actions={incidents.data?.length ? (
        <label className="flex items-center gap-2 text-[13px] text-ink-2">Incident
          <select className="rounded border border-line bg-surface px-2 py-1 text-ink" value={incidentParam ?? String(g.data?.incident_id ?? "")}
            onChange={(e) => setParams({ incident: e.target.value })}>
            {incidents.data.map((i) => <option key={i.id} value={i.id}>#{i.id} {i.title}</option>)}
          </select>
        </label>) : undefined}>
      <ErrorNote error={g.error} />
      {flow && flow.nodes.length ? (
        <div className="grid gap-5 xl:grid-cols-[1fr_300px]">
          <div className="h-[560px] overflow-hidden rounded-md border border-line bg-[#f6f8f9]">
            <ReactFlow nodes={flow.nodes} edges={flow.edges} nodeTypes={nodeTypes} fitView fitViewOptions={{ padding: 0.2 }}
              proOptions={{ hideAttribution: true }} nodesDraggable minZoom={0.3}>
              <Background color="#d5dbe1" gap={20} />
              <Controls showInteractive={false} />
            </ReactFlow>
          </div>
          <Panel title="Fault probability">
            {ranked.length ? (
              <ol className="space-y-2.5">
                {ranked.map((n) => (
                  <li key={n.id}>
                    <div className="flex justify-between text-[13px]"><span className="font-medium">{n.id}</span><span>{pct(n.fault_probability, 1)}</span></div>
                    <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-line-2"><div className="h-full" style={{ width: `${n.fault_probability! * 100}%`, background: heat(n.fault_probability) }} /></div>
                  </li>
                ))}
              </ol>
            ) : <p className="text-ink-2">No localization results for this incident.</p>}
            <p className="mt-4 border-t border-line-2 pt-3 text-[12.5px] text-ink-3">
              Probabilities come from a GraphSAGE model trained only on simulated systems. Each node sums messages from its callers and callees separately.
            </p>
          </Panel>
        </div>
      ) : g.data && <Empty title="No services discovered yet">Ingest telemetry first. Services and their dependencies are discovered from traces.</Empty>}
    </Page>
  );
}
