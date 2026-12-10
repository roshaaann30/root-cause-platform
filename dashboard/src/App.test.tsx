import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { App } from "./App";
import { UNAUTHORIZED_EVENT } from "./lib/api";
import { fakeApi, reviewer } from "./test/fakeApi";

const overview = {
  totals: { incidents: 0, open_incidents: 0, active_investigations: 0, anomalies: 0, services: 0, verified_patches: 0,
    spans: 0, logs: 0 },
  mttr_seconds: null, mean_time_to_diagnosis_seconds: null, mean_investigation_seconds: null,
  fix_acceptance_rate: null, human_decisions: 0, severity: {}, model: {}, recent_incidents: [], traffic: [],
};

function renderApp() {
  return render(<MemoryRouter><App /></MemoryRouter>);
}

describe("authentication flow", () => {
  it("shows the sign-in form when there is no session", async () => {
    fakeApi({ "GET /auth/me": { status: 401, body: { detail: "authentication required" } } });
    renderApp();
    expect(await screen.findByRole("form", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.queryByText("Overview")).not.toBeInTheDocument();
  });

  it("signs in with cookie mode and then shows the dashboard with the user's identity", async () => {
    let signedIn = false;
    const { calls } = fakeApi({
      "GET /auth/me": () => (signedIn ? { body: reviewer } : { status: 401, body: { detail: "no" } }),
      "POST /auth/login": () => {
        signedIn = true;
        return { body: { user: reviewer, expires_at: "2030-01-01T00:00:00Z" } };
      },
      "GET /overview": { body: overview },
      "GET /health": { body: { status: "ok", llm_provider: "offline", sandbox: "linux-namespaces", queue: {} } },
    });
    renderApp();
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Username"), "rita");
    await user.type(screen.getByLabelText("Password"), "correct horse battery");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("rita")).toBeInTheDocument();
    expect(screen.getByText(/\(reviewer\)/)).toBeInTheDocument();
    const login = calls.find((c) => c.path === "/auth/login")!;
    expect(login.body).toEqual({ username: "rita", password: "correct horse battery", mode: "cookie" });
  });

  it("reports wrong credentials without leaving the sign-in form", async () => {
    fakeApi({
      "GET /auth/me": { status: 401, body: { detail: "no" } },
      "POST /auth/login": { status: 401, body: { detail: "invalid credentials" } },
    });
    renderApp();
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Username"), "rita");
    await user.type(screen.getByLabelText("Password"), "nope");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Incorrect username or password.");
  });

  it("returns to sign-in when the session expires mid-use", async () => {
    fakeApi({
      "GET /auth/me": { body: reviewer },
      "GET /overview": { body: overview },
      "GET /health": { body: { status: "ok", llm_provider: "offline", sandbox: "x", queue: {} } },
    });
    renderApp();
    expect(await screen.findByText("rita")).toBeInTheDocument();
    window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    await waitFor(() => expect(screen.getByRole("form", { name: "Sign in" })).toBeInTheDocument());
  });

  it("signs out by revoking the session on the server", async () => {
    const { calls } = fakeApi({
      "GET /auth/me": { body: reviewer },
      "POST /auth/logout": { body: { status: "logged_out" } },
      "GET /overview": { body: overview },
      "GET /health": { body: { status: "ok", llm_provider: "offline", sandbox: "x", queue: {} } },
    });
    renderApp();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("form", { name: "Sign in" })).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST" && c.path === "/auth/logout")).toBe(true);
  });
});
