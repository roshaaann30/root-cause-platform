import { vi } from "vitest";

export interface Call {
  method: string;
  path: string;
  headers: Record<string, string>;
  body: unknown;
  credentials: RequestCredentials | undefined;
}

type Handler = (call: Call) => { status?: number; body?: unknown } | undefined;

/**
 * Replaces global fetch with a tiny router over `METHOD /path` keys (query string ignored).
 * Unmatched requests fail the test loudly with a 599 so missing mocks never pass silently.
 */
export function fakeApi(routes: Record<string, Handler | { status?: number; body?: unknown }>) {
  const calls: Call[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    const method = (init?.method ?? "GET").toUpperCase();
    const call: Call = {
      method,
      path: url.pathname.replace(/^\/api/, ""),
      headers: Object.fromEntries(Object.entries((init?.headers ?? {}) as Record<string, string>)),
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
      credentials: init?.credentials,
    };
    calls.push(call);
    const route = routes[`${method} ${call.path}`];
    const res = typeof route === "function" ? route(call) : route;
    if (!res) return new Response(JSON.stringify({ detail: `unmocked ${method} ${call.path}` }), { status: 599 });
    return new Response(JSON.stringify(res.body ?? {}), {
      status: res.status ?? 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls, fetchMock };
}

export const reviewer = { id: 2, username: "rita", role: "reviewer", is_active: true } as const;
export const viewer = { id: 3, username: "vic", role: "viewer", is_active: true } as const;
