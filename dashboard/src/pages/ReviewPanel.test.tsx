import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { Patch } from "../lib/api";
import { AuthProvider } from "../lib/auth";
import { fakeApi, reviewer, viewer } from "../test/fakeApi";
import { ReviewPanel } from "./Fixes";

const patch = (over: Partial<Patch> = {}): Patch => ({
  id: 11, investigation_id: 4, incident_id: 2, iteration: 1, files: ["shopapp/payments/pricing.py"],
  diff: "", rationale: "revert", evidence: [], base_commit: "abc", status: "verified",
  created_at: "2026-12-10T10:00:00Z", staging_branch: null, verifications: [], approvals: [], ...over,
});

function renderPanel(p: Patch, onDone = vi.fn()) {
  render(<AuthProvider><ReviewPanel patch={p} onDone={onDone} /></AuthProvider>);
  return onDone;
}

describe("human review of a patch", () => {
  it("a reviewer approves a verified patch; the request carries only the comment", async () => {
    const { calls } = fakeApi({
      "GET /auth/me": { body: reviewer },
      "POST /patches/11/approve": { body: patch({ status: "approved" }) },
    });
    const onDone = renderPanel(patch());
    expect(await screen.findByText(/recorded as/)).toHaveTextContent("rita");
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Comment"), "matches the trace");
    await user.click(screen.getByRole("button", { name: "Approve to staging" }));
    await waitFor(() => expect(onDone).toHaveBeenCalled());
    const req = calls.find((c) => c.path === "/patches/11/approve")!;
    expect(req.body).toEqual({ comment: "matches the trace" });
    expect(req.headers["X-RCP-CSRF"]).toBe("1");
  });

  it("there is no field to type a reviewer name", async () => {
    fakeApi({ "GET /auth/me": { body: reviewer } });
    renderPanel(patch());
    await screen.findByText(/recorded as/);
    expect(screen.queryByPlaceholderText("your name")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Reviewer")).not.toBeInTheDocument();
  });

  it("a viewer sees the patch but every decision button is disabled", async () => {
    fakeApi({ "GET /auth/me": { body: viewer } });
    renderPanel(patch());
    expect(await screen.findByText(/can view patches but not approve/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve to staging" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Decline" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Run verification again" })).toBeDisabled();
  });

  it("an unverified patch can be declined but not approved", async () => {
    fakeApi({ "GET /auth/me": { body: reviewer } });
    renderPanel(patch({ status: "rejected" }));
    await screen.findByText(/recorded as/);
    expect(screen.getByText(/did not pass verification/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve to staging" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Decline" })).toBeEnabled();
  });

  it("shows the server's refusal (e.g. already decided by someone else)", async () => {
    fakeApi({
      "GET /auth/me": { body: reviewer },
      "POST /patches/11/approve": { status: 409, body: { detail: "patch already approved" } },
    });
    const onDone = renderPanel(patch());
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Approve to staging" }));
    expect(await screen.findByText(/patch already approved/)).toBeInTheDocument();
    expect(onDone).not.toHaveBeenCalled();
  });

  it("a decided patch shows who decided, as recorded by the server", async () => {
    fakeApi({ "GET /auth/me": { body: viewer } });
    renderPanel(patch({
      status: "approved", staging_branch: "staging/incident-2-patch-11",
      approvals: [{ decision: "approved", reviewer: "rita", reviewer_user_id: 2, comment: "ok",
        created_at: "2026-12-10T11:00:00Z" }],
    }));
    expect(await screen.findByText("rita")).toBeInTheDocument();
    expect(screen.getByText(/staging\/incident-2-patch-11/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve to staging" })).not.toBeInTheDocument();
  });

  it("queuing re-verification surfaces failures instead of swallowing them", async () => {
    fakeApi({
      "GET /auth/me": { body: reviewer },
      "POST /patches/11/verify": { status: 503, body: { detail: "queue unavailable" } },
    });
    renderPanel(patch());
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Run verification again" }));
    expect(await screen.findByText(/queue unavailable/)).toBeInTheDocument();
  });
});
