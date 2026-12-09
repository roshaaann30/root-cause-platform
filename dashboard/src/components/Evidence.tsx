import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { api } from "../lib/api";
import { dateTime, ms, refKind, refLabel } from "../lib/format";

type Opener = (ref: string) => void;
const EvidenceCtx = createContext<Opener>(() => {});

export function EvidenceTag({ refId, title }: { refId: string; title?: string }) {
  const open = useContext(EvidenceCtx);
  const kind = refKind(refId);
  return (
    <button type="button" className="evidence-tag" style={{ ["--tag" as string]: `var(--color-ev-${kind}, var(--color-ink-2))` }}
      title={title ?? refId} onClick={() => open(refId)}>
      {refLabel(refId)}
    </button>
  );
}

/** Provides a drawer that resolves any evidence reference to the underlying raw record. */
export function EvidenceProvider({ children, index }: { children: ReactNode; index?: Record<string, string> }) {
  const [ref, setRef] = useState<string | null>(null);
  return (
    <EvidenceCtx.Provider value={setRef}>
      {children}
      {ref && <EvidenceDrawer refId={ref} note={index?.[ref]} onClose={() => setRef(null)} />}
    </EvidenceCtx.Provider>
  );
}

function EvidenceDrawer({ refId, note, onClose }: { refId: string; note?: string; onClose: () => void }) {
  const [data, setData] = useState<any>();
  const [error, setError] = useState<string>();
  const kind = refKind(refId);
  const value = refId.slice(kind.length + 1);

  useEffect(() => {
    setData(undefined);
    setError(undefined);
    const load =
      kind === "log" ? api.log(Number(value))
      : kind === "trace" ? api.trace(value)
      : null;
    load?.then(setData).catch((e: Error) => setError(e.message));
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [refId, kind, value, onClose]);

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-ink/25" onClick={onClose} role="presentation">
      <aside role="dialog" aria-label={`Evidence ${refId}`} onClick={(e) => e.stopPropagation()}
        className="scroll-thin h-full w-full max-w-[640px] overflow-y-auto border-l border-line bg-surface shadow-[-12px_0_32px_rgba(24,34,46,0.12)]">
        <div className="sticky top-0 flex items-center justify-between border-b border-line bg-surface px-5 py-3">
          <div className="min-w-0">
            <div className="text-[13px] text-ink-2">Evidence record</div>
            <div className="truncate font-mono text-[13px]">{refId}</div>
          </div>
          <button className="rounded px-2 py-1 text-ink-2 hover:bg-paper" onClick={onClose} aria-label="Close">Close</button>
        </div>
        <div className="space-y-4 p-5">
          {note && <p className="text-ink-2">{note}</p>}
          {error && <p className="text-fault">Couldn't load this record: {error}</p>}
          {kind === "log" && data && <LogRecord log={data} />}
          {kind === "trace" && data && <TraceView spans={data.spans} />}
          {!["log", "trace"].includes(kind) && (
            <p className="text-ink-2">
              This reference was returned by the <span className="font-mono">{kind}</span> tool during the investigation and
              is recorded in the evidence ledger. Its contents are shown in the investigation timeline.
            </p>
          )}
        </div>
      </aside>
    </div>
  );
}

function LogRecord({ log }: { log: any }) {
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-[110px_1fr] gap-y-1 text-[13px]">
        <span className="text-ink-2">Time</span><span>{dateTime(log.ts)}</span>
        <span className="text-ink-2">Service</span><span>{log.service}</span>
        <span className="text-ink-2">Level</span><span className={log.level === "ERROR" ? "text-fault" : ""}>{log.level}</span>
        <span className="text-ink-2">Trace</span>{log.trace_id ? <span><EvidenceTag refId={`trace:${log.trace_id}`} /></span> : <span>–</span>}
      </div>
      <p className="font-medium">{log.message}</p>
      {log.exception && (
        <pre className="scroll-thin overflow-x-auto rounded border border-line bg-paper p-3 font-mono text-[11.5px] leading-relaxed">{log.exception}</pre>
      )}
    </div>
  );
}

export function TraceView({ spans }: { spans: any[] }) {
  const total = Math.max(...spans.map((s) => s.offset_ms + s.duration_ms), 1);
  const depth = new Map<string, number>();
  for (const s of spans) depth.set(s.span_id, s.parent_span_id && depth.has(s.parent_span_id) ? depth.get(s.parent_span_id)! + 1 : 0);
  return (
    <div className="space-y-1">
      <div className="mb-2 text-[13px] text-ink-2">{spans.length} spans over {ms(total)}</div>
      {spans.map((s) => (
        <div key={s.span_id} className="grid grid-cols-[minmax(0,44%)_1fr] items-center gap-3 text-[12.5px]">
          <div className="truncate" style={{ paddingLeft: depth.get(s.span_id)! * 12 }} title={s.name}>
            <span className={s.status === "ERROR" ? "font-semibold text-fault" : ""}>{s.service}</span>
            <span className="text-ink-3"> {s.name}</span>
            {s.exception && <span className="ml-1 text-fault">({s.exception})</span>}
          </div>
          <div className="relative h-4 rounded-sm bg-line-2">
            <div className={`absolute top-0 h-4 rounded-sm ${s.status === "ERROR" ? "bg-fault" : s.kind === "CLIENT" ? "bg-ev-trace/50" : "bg-ev-trace"}`}
              style={{ left: `${(s.offset_ms / total) * 100}%`, width: `${Math.max(0.6, (s.duration_ms / total) * 100)}%` }} />
          </div>
        </div>
      ))}
    </div>
  );
}
