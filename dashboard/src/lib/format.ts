export const pct = (v: number | null | undefined, digits = 1) =>
  v == null || Number.isNaN(v) ? "–" : `${(v * 100).toFixed(digits)}%`;

export const ms = (v: number | null | undefined) =>
  v == null ? "–" : v >= 1000 ? `${(v / 1000).toFixed(2)} s` : `${v.toFixed(v < 10 ? 1 : 0)} ms`;

export function duration(seconds: number | null | undefined): string {
  if (seconds == null) return "–";
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  if (m < 60) return `${m} min ${s} s`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

export const time = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "–";

export const dateTime = (iso: string | null | undefined) =>
  iso
    ? new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" })
    : "–";

export const shortSha = (s: string) => s.slice(0, 8);

export const human = (s: string) => s.replaceAll("_", " ");

export function refKind(ref: string): string {
  return ref.split(":")[0];
}

export function refLabel(ref: string): string {
  const [kind, ...rest] = ref.split(":");
  const value = rest.join(":");
  if (kind === "commit" || kind === "trace" || kind === "span") return `${kind} ${value.slice(0, 10)}`;
  if (kind === "file") return value;
  return `${kind} ${value}`;
}
