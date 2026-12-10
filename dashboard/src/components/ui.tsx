import type { ReactNode } from "react";
import { human } from "../lib/format";

export function Page({ title, lead, actions, children }: { title: string; lead?: ReactNode; actions?: ReactNode; children: ReactNode }) {
  return (
    <div className="mx-auto w-full max-w-[1400px] px-5 py-6 md:px-8 md:py-8">
      <header className="mb-6 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-[26px] font-semibold leading-tight tracking-[-0.01em]">{title}</h1>
          {lead && <p className="mt-1 max-w-[70ch] text-ink-2">{lead}</p>}
        </div>
        {actions}
      </header>
      {children}
    </div>
  );
}

export function Panel({ title, aside, children, className = "", pad = true }: {
  title?: ReactNode; aside?: ReactNode; children: ReactNode; className?: string; pad?: boolean;
}) {
  return (
    <section className={`rounded-md border border-line bg-surface ${className}`}>
      {title && (
        <div className="flex items-center justify-between gap-3 border-b border-line-2 px-4 py-2.5">
          <h2 className="text-[15px] font-semibold">{title}</h2>
          {aside}
        </div>
      )}
      <div className={pad ? "p-4" : ""}>{children}</div>
    </section>
  );
}

export function Metric({ label, value, note, tone }: { label: string; value: ReactNode; note?: ReactNode; tone?: "fault" | "ok" | "warn" }) {
  const color = tone === "fault" ? "text-fault" : tone === "ok" ? "text-ok" : tone === "warn" ? "text-warn" : "text-ink";
  return (
    <div className="min-w-0 px-4 py-3">
      <div className="text-[13px] text-ink-2">{label}</div>
      <div className={`mt-0.5 text-[24px] font-semibold leading-tight ${color}`}>{value}</div>
      {note && <div className="mt-0.5 text-[12px] text-ink-3">{note}</div>}
    </div>
  );
}

const SEVERITY: Record<string, string> = {
  critical: "bg-fault text-white",
  high: "bg-fault-soft text-fault",
  medium: "bg-warn-soft text-warn",
  low: "bg-line-2 text-ink-2",
};

export function SeverityBadge({ severity }: { severity: string }) {
  return <span className={`rounded px-1.5 py-0.5 text-[12px] font-semibold ${SEVERITY[severity] ?? SEVERITY.low}`}>{severity}</span>;
}

const STATUS: Record<string, string> = {
  open: "text-fault",
  investigating: "text-signal",
  diagnosed: "text-warn",
  fix_verified: "text-ok",
  resolved: "text-ok",
  queued: "text-ink-3",
  running: "text-signal",
  completed: "text-ok",
  failed: "text-fault",
  proposed: "text-ink-2",
  verifying: "text-signal",
  verified: "text-ok",
  rejected: "text-fault",
  approved: "text-ok",
  declined: "text-ink-3",
  passed: "text-ok",
  error: "text-fault",
};

export function Status({ value }: { value: string }) {
  return (
    <span className={`inline-flex items-center gap-1.5 text-[13px] font-medium ${STATUS[value] ?? "text-ink-2"}`}>
      <span className="h-1.5 w-1.5 rounded-full bg-current" />
      {human(value)}
    </span>
  );
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="rounded-md border border-dashed border-line bg-surface/60 px-6 py-10 text-center">
      <div className="font-semibold">{title}</div>
      {children && <div className="mx-auto mt-1 max-w-[60ch] text-ink-2">{children}</div>}
    </div>
  );
}

export function ErrorNote({ error }: { error?: string }) {
  if (!error) return null;
  return <div className="rounded-md border border-fault/40 bg-fault-soft px-3 py-2 text-[13px] text-fault">Couldn't load data: {error}</div>;
}

export function Button({ children, onClick, variant = "primary", disabled, type = "button", title }: {
  children: ReactNode; onClick?: () => void; variant?: "primary" | "secondary" | "danger"; disabled?: boolean; type?: "button" | "submit";
  title?: string;
}) {
  const styles = {
    primary: "bg-signal text-white hover:bg-[#2639a8]",
    secondary: "border border-line bg-surface text-ink hover:bg-paper",
    danger: "border border-fault/50 bg-surface text-fault hover:bg-fault-soft",
  }[variant];
  return (
    <button type={type} disabled={disabled} onClick={onClick} title={title}
      className={`rounded-md px-3 py-1.5 text-[13px] font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${styles}`}>
      {children}
    </button>
  );
}

export function Bar({ value, tone = "signal" }: { value: number; tone?: "signal" | "fault" | "ok" }) {
  const bg = tone === "fault" ? "bg-fault" : tone === "ok" ? "bg-ok" : "bg-signal";
  return (
    <div className="h-1.5 w-full overflow-hidden rounded-full bg-line-2">
      <div className={`h-full ${bg}`} style={{ width: `${Math.max(0, Math.min(1, value)) * 100}%` }} />
    </div>
  );
}
