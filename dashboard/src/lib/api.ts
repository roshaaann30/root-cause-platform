// Typed client for the platform API.

export type Severity = "critical" | "high" | "medium" | "low";

export interface IncidentBrief {
  id: number;
  title: string;
  status: string;
  severity: Severity;
  started_at: string;
  detected_at: string;
  resolved_at: string | null;
  affected_services: string[];
  anomaly_count: number;
  detectors: string[];
}

export interface Anomaly {
  id: number;
  service: string;
  window_start: string;
  detector: string;
  metric: string;
  score: number;
  observed: number | null;
  baseline: number | null;
}

export interface Ranked {
  service: string;
  score: number;
}

export interface SeriesPoint {
  t: string;
  error_rate: number;
  p95_ms: number;
  requests: number;
  cpu: number | null;
  memory_mb: number | null;
  deploy: boolean;
}

export interface IncidentDetail extends IncidentBrief {
  summary: Record<string, unknown>;
  anomalies: Anomaly[];
  localization: Record<string, Ranked[]>;
  primary_localization_method?: string;
  series: Record<string, SeriesPoint[]>;
  deployments: { service: string; commit: string; deployed_at: string }[];
  investigations: Investigation[];
  evaluation_label: { scenario: string; fault_type: string; root_cause: string; started_at: string } | null;
}

export interface Step {
  seq: number;
  kind: string;
  title: string;
  detail: Record<string, any>;
  created_at: string;
}

export interface Report {
  incident_id: number;
  suspected_service: string;
  fault_category: string;
  summary: string;
  evidence_chain: { ref: string; observation: string }[];
  trace_ids: string[];
  log_refs: string[];
  commit_hashes: string[];
  confidence: number;
  confidence_label: "low" | "medium" | "high";
  alternative_explanations: { service: string; explanation: string; why_less_likely: string }[];
  recommended_next_step: string;
  code_location: { file: string; line: number | null } | null;
  remediation: string;
  investigation_seconds?: number;
  verified_patch_id?: number | null;
  patch_attempts?: number;
  evidence_index?: Record<string, string>;
}

export interface Investigation {
  id: number;
  incident_id: number;
  status: string;
  provider: string;
  started_at: string;
  finished_at: string | null;
  report: Report | null;
  error: string | null;
  tool_calls: number;
  steps?: Step[];
  patches?: Patch[];
}

export interface SuiteResult {
  suite: string;
  passed: number;
  failed: number;
  errors: number;
  skipped: number;
  duration_s: number;
  timed_out: boolean;
  failing_tests: string[];
  output_tail: string;
}

export interface VerificationRun {
  id: number;
  status: string;
  sandbox: string;
  baseline: Record<string, SuiteResult>;
  patched: Record<string, SuiteResult>;
  verdict_reason: string;
  log: string;
  duration_s: number;
  created_at: string;
}

export interface Patch {
  id: number;
  investigation_id: number;
  incident_id: number;
  iteration: number;
  files: string[];
  diff: string;
  rationale: string;
  evidence: string[];
  base_commit: string;
  status: string;
  created_at: string;
  staging_branch: string | null;
  verifications: VerificationRun[];
  approvals?: {
    decision: string;
    reviewer: string;
    reviewer_user_id: number | null;
    comment: string | null;
    created_at: string;
  }[];
}

export interface GraphData {
  incident_id: number | null;
  nodes: {
    id: string;
    kind: string;
    fault_probability: number | null;
    health: { error_rate: number; p95_ms: number; requests: number } | null;
  }[];
  edges: { source: string; target: string; call_count: number; calls: number; errors: number }[];
}

export interface Overview {
  totals: Record<string, number>;
  mttr_seconds: number | null;
  mean_time_to_diagnosis_seconds: number | null;
  mean_investigation_seconds: number | null;
  fix_acceptance_rate: number | null;
  human_decisions: number;
  severity: Record<string, number>;
  model: Record<string, any>;
  recent_incidents: IncidentBrief[];
  traffic: { t: string; requests: number; errors: number; anomalies: number }[];
}

export type Role = "viewer" | "reviewer" | "admin";

export interface User {
  id: number;
  username: string;
  role: Role;
  is_active: boolean;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    detail: string,
  ) {
    super(`${status}: ${detail}`);
  }
}

/** Fired when the session is missing or expired, so the app can show the sign-in screen. */
export const UNAUTHORIZED_EVENT = "rcp:unauthorized";

const SAFE = new Set(["GET", "HEAD", "OPTIONS"]);

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const res = await fetch(`/api${path}`, {
    ...init,
    method,
    // the session lives in an HttpOnly cookie; JavaScript never sees the token
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(SAFE.has(method) ? {} : { "X-RCP-CSRF": "1" }),
      ...(init?.headers ?? {}),
    },
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? detail);
    } catch {
      /* not json */
    }
    if (res.status === 401 && path !== "/auth/login") window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

export const canReview = (user: User | null | undefined) => user?.role === "reviewer" || user?.role === "admin";

export const api = {
  overview: () => request<Overview>("/overview"),
  incidents: () => request<IncidentBrief[]>("/incidents"),
  incident: (id: number) => request<IncidentDetail>(`/incidents/${id}`),
  logs: (id: number, params: Record<string, string>) =>
    request<any[]>(`/incidents/${id}/logs?${new URLSearchParams(params)}`),
  log: (id: number) => request<any>(`/logs/${id}`),
  trace: (id: string) => request<{ trace_id: string; spans: any[] }>(`/traces/${id}`),
  graph: (incidentId?: number) => request<GraphData>(`/graph${incidentId ? `?incident_id=${incidentId}` : ""}`),
  investigate: (incidentId: number) =>
    request<{ investigation_id: number; status: string }>(`/incidents/${incidentId}/investigate`, { method: "POST" }),
  investigations: () => request<Investigation[]>("/investigations"),
  investigation: (id: number) => request<Investigation>(`/investigations/${id}`),
  patches: () => request<Patch[]>("/patches"),
  patch: (id: number) => request<Patch>(`/patches/${id}`),
  reverify: (id: number) => request<{ status: string }>(`/patches/${id}/verify`, { method: "POST" }),
  // the reviewer is whoever is signed in: the server derives it from the session, never from the body
  decide: (id: number, decision: "approve" | "decline", comment: string) =>
    request<Patch>(`/patches/${id}/${decision}`, { method: "POST", body: JSON.stringify({ comment: comment || null }) }),
  login: (username: string, password: string) =>
    request<{ user: User; expires_at: string }>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password, mode: "cookie" }),
    }),
  logout: () => request<{ status: string }>("/auth/logout", { method: "POST" }),
  me: () => request<User>("/auth/me"),
  evaluation: () => request<{ offline?: any; live?: any }>("/evaluation"),
  health: () => request<{ status: string; llm_provider: string; sandbox: string }>("/health"),
};
