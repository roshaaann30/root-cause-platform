import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { AuthProvider } from "../lib/auth";
import { fakeApi, reviewer, viewer } from "../test/fakeApi";
import { IncidentsPage } from "./Incidents";

const brief = { id: 5, title: "payments error rate up", status: "open", severity: "high",
  started_at: "2026-12-10T10:00:00Z", detected_at: "2026-12-10T10:00:30Z", resolved_at: null,
  affected_services: ["payments", "orders"], anomaly_count: 3, detectors: ["zscore"] };
const detail = { ...brief, summary: {}, anomalies: [], localization: {}, series: {}, deployments: [],
  investigations: [], evaluation_label: null };

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <Routes>
          <Route path="/incidents/:id" element={<IncidentsPage />} />
          <Route path="/investigations/:id" element={<p>investigation page</p>} />
        </Routes>
      </AuthProvider>
    </MemoryRouter>,
  );
}

describe("starting an investigation", () => {
  it("a reviewer queues an investigation and is taken to it", async () => {
    const { calls } = fakeApi({
      "GET /auth/me": { body: reviewer },
      "GET /incidents": { body: [brief] },
      "GET /incidents/5": { body: detail },
      "POST /incidents/5/investigate": { status: 202, body: { investigation_id: 9, job_id: 31, status: "queued" } },
    });
    renderAt("/incidents/5");
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Investigate" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    expect(await screen.findByText("investigation page")).toBeInTheDocument();
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.path).toBe("/incidents/5/investigate");
    expect(post.headers["X-RCP-CSRF"]).toBe("1");
  });

  it("a viewer cannot start one", async () => {
    fakeApi({
      "GET /auth/me": { body: viewer },
      "GET /incidents": { body: [brief] },
      "GET /incidents/5": { body: detail },
    });
    renderAt("/incidents/5");
    const button = await screen.findByRole("button", { name: "Investigate" });
    await waitFor(() => expect(screen.getByText("payments error rate up", { selector: "h2" })).toBeInTheDocument());
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", "Requires the reviewer or admin role");
  });

  it("an investigation already in the queue blocks a duplicate request", async () => {
    fakeApi({
      "GET /auth/me": { body: reviewer },
      "GET /incidents": { body: [brief] },
      "GET /incidents/5": { body: { ...detail, investigations: [{ id: 8, incident_id: 5, status: "retrying",
        provider: "offline-heuristic", started_at: "2026-12-10T10:01:00Z", finished_at: null, report: null,
        error: null, tool_calls: 0 }] } },
    });
    renderAt("/incidents/5");
    const again = await screen.findByRole("button", { name: "Investigate again" });
    await waitFor(() => expect(again).toBeDisabled());
  });

  it("shows the reason when the server refuses", async () => {
    fakeApi({
      "GET /auth/me": { body: reviewer },
      "GET /incidents": { body: [brief] },
      "GET /incidents/5": { body: detail },
      "POST /incidents/5/investigate": { status: 403, body: { detail: "requires role 'reviewer' or higher" } },
    });
    renderAt("/incidents/5");
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Investigate" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent("requires role 'reviewer' or higher");
  });

  it("shows a loading state, then an error if the incident cannot be loaded", async () => {
    const { fetchMock } = fakeApi({
      "GET /auth/me": { body: reviewer },
      "GET /incidents": { body: [brief] },
    });
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const routed = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation(async (input, init) => {
      if (String(input).endsWith("/incidents/5")) {
        await gate; // hold the request open so the loading state is observable
        return new Response(JSON.stringify({ detail: "database unavailable" }), { status: 500 });
      }
      return routed(input, init);
    });
    renderAt("/incidents/5");
    expect(await screen.findByText("Loading incident…")).toBeInTheDocument();
    release();
    expect(await screen.findByText(/database unavailable/)).toBeInTheDocument();
    expect(screen.queryByText("Loading incident…")).not.toBeInTheDocument();
  });
});
