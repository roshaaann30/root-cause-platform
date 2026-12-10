import { describe, expect, it, vi } from "vitest";
import { api, ApiError, canReview, UNAUTHORIZED_EVENT } from "./api";
import { fakeApi } from "../test/fakeApi";

describe("API client", () => {
  it("sends the session cookie and adds the CSRF header only to state-changing requests", async () => {
    const { calls } = fakeApi({
      "GET /incidents": { body: [] },
      "POST /patches/7/approve": { body: { id: 7, status: "approved" } },
    });
    await api.incidents();
    await api.decide(7, "approve", "looks right");
    expect(calls[0].credentials).toBe("same-origin");
    expect(calls[0].headers["X-RCP-CSRF"]).toBeUndefined();
    expect(calls[1].headers["X-RCP-CSRF"]).toBe("1");
  });

  it("never sends a reviewer name: identity comes from the session", async () => {
    const { calls } = fakeApi({ "POST /patches/3/decline": { body: {} } });
    await api.decide(3, "decline", "");
    expect(calls[0].body).toEqual({ comment: null });
    expect(JSON.stringify(calls[0].body)).not.toContain("reviewer");
  });

  it("turns error responses into ApiError with the server detail", async () => {
    fakeApi({ "POST /patches/9/approve": { status: 409, body: { detail: "patch already approved" } } });
    const err = await api.decide(9, "approve", "x").catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(409);
    expect(err.message).toContain("patch already approved");
  });

  it("announces an expired session so the app can return to sign-in", async () => {
    fakeApi({ "GET /overview": { status: 401, body: { detail: "authentication required" } } });
    const listener = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, listener);
    await expect(api.overview()).rejects.toThrow("401");
    window.removeEventListener(UNAUTHORIZED_EVENT, listener);
    expect(listener).toHaveBeenCalledOnce();
  });

  it("a failed sign-in does not count as an expired session", async () => {
    fakeApi({ "POST /auth/login": { status: 401, body: { detail: "invalid credentials" } } });
    const listener = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, listener);
    await expect(api.login("a", "b")).rejects.toThrow();
    window.removeEventListener(UNAUTHORIZED_EVENT, listener);
    expect(listener).not.toHaveBeenCalled();
  });

  it("only reviewers and admins may review", () => {
    expect(canReview({ id: 1, username: "a", role: "admin", is_active: true })).toBe(true);
    expect(canReview({ id: 1, username: "r", role: "reviewer", is_active: true })).toBe(true);
    expect(canReview({ id: 1, username: "v", role: "viewer", is_active: true })).toBe(false);
    expect(canReview(null)).toBe(false);
  });
});
