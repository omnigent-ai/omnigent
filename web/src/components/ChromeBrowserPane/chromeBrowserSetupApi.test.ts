import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import {
  cancelChromeBrowserSetup,
  chromeBrowserMenuOptions,
  chromeBrowserSignInAvailable,
  copySignIns,
  getChromeBrowserSetup,
  previewCopySignIns,
  resetChromeBrowser,
  startChromeBrowserSetup,
} from "./chromeBrowserSetupApi";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  WRONG_REPLICA_CODE: "wrong_replica",
}));

function answer(status: number, body: unknown) {
  vi.mocked(authenticatedFetch).mockResolvedValue(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

afterEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
});

describe("chromeBrowserSetupApi", () => {
  it("calls each owner route on the session", async () => {
    answer(200, { status: "ok" });

    await startChromeBrowserSetup("conv 1");
    await getChromeBrowserSetup("conv 1");
    await cancelChromeBrowserSetup("conv 1");
    await resetChromeBrowser("conv 1");

    expect(vi.mocked(authenticatedFetch).mock.calls).toEqual([
      [
        "/v1/sessions/conv%201/resources/chrome_browser/setup",
        { method: "POST", retryRateLimited: false },
      ],
      [
        "/v1/sessions/conv%201/resources/chrome_browser/setup",
        { method: "GET", retryRateLimited: false },
      ],
      [
        "/v1/sessions/conv%201/resources/chrome_browser/setup/cancel",
        { method: "POST", retryRateLimited: false },
      ],
      [
        "/v1/sessions/conv%201/resources/chrome_browser/reset",
        { method: "POST", retryRateLimited: false },
      ],
    ]);
  });

  it("reads a refusal's status and reason, e.g. a host too old for setup", async () => {
    answer(409, { status: "not_supported", error: "This session's host is too old." });

    expect(await startChromeBrowserSetup("conv_1")).toEqual({
      status: "not_supported",
      error: "This session's host is too old.",
    });
  });

  it("reads who started a running setup, and when the profile last finished one", async () => {
    answer(200, {
      status: "running",
      setup_id: "s1",
      started_by_session: "conv_2",
      setup_completed_at: "2026-01-01T00:00:00+00:00",
    });

    expect(await getChromeBrowserSetup("conv_1")).toEqual({
      status: "running",
      startedBySession: "conv_2",
      setupCompletedAt: "2026-01-01T00:00:00+00:00",
    });
  });

  it("turns an answer without a status into an error with the server's detail", async () => {
    answer(404, { error: { code: "NOT_FOUND", message: "Session not found." } });
    expect(await resetChromeBrowser("conv_1")).toEqual({
      status: "error",
      error: "Session not found.",
    });

    answer(500, { detail: "Internal error." });
    expect(await resetChromeBrowser("conv_1")).toEqual({
      status: "error",
      error: "Internal error.",
    });
  });

  it("says only the owner can act when the server refuses a non-owner", async () => {
    answer(403, { error: { code: "FORBIDDEN", message: "Forbidden" } });

    expect(await startChromeBrowserSetup("conv_1")).toEqual({
      status: "error",
      error: "Only the session owner can set up or reset this browser.",
    });
  });

  it("explains a wrong-replica answer the fetch layer couldn't re-address", async () => {
    answer(400, {
      error: { code: "wrong_replica", message: "Host is on another replica; resend with header" },
    });

    expect(await getChromeBrowserSetup("conv_1")).toEqual({
      status: "error",
      error:
        "This session's host is connected to another server replica right now. Try again in a moment.",
    });
  });

  it("reads a running setup's progress message as no error", async () => {
    answer(200, { status: "running", message: "Finish signing in in the Chrome window." });

    expect(await getChromeBrowserSetup("conv_1")).toEqual({ status: "running" });
  });

  it("says the server is unreachable when the request fails", async () => {
    vi.mocked(authenticatedFetch).mockRejectedValue(new TypeError("Failed to fetch"));

    expect(await startChromeBrowserSetup("conv_1")).toEqual({
      status: "error",
      error: "Couldn't reach the server. Try again.",
    });
  });

  it("sends a chosen start page as the setup's body", async () => {
    answer(200, { status: "started", setup_id: "s1", close_when_done: true });

    expect(await startChromeBrowserSetup("conv_1", "https://sso.example.com/")).toEqual({
      status: "started",
      closeWhenDone: true,
    });

    expect(vi.mocked(authenticatedFetch).mock.calls).toEqual([
      [
        "/v1/sessions/conv_1/resources/chrome_browser/setup",
        {
          method: "POST",
          retryRateLimited: false,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ start_url: "https://sso.example.com/" }),
        },
      ],
    ]);
  });

  it("reads whether the host can open a sign-in window", async () => {
    answer(200, { status: "idle", sign_in_available: true });
    expect(await chromeBrowserSignInAvailable("conv_1")).toBe(true);
    answer(200, { status: "idle" });
    expect(await chromeBrowserSignInAvailable("conv_1")).toBe(false);
    answer(409, { status: "not_supported", error: "This session's host is too old." });
    expect(await chromeBrowserSignInAvailable("conv_1")).toBe(false);
    // No answer is not a no: the pane asks again on the next connection.
    answer(409, { status: "offline", error: "This session's host isn't connected." });
    expect(await chromeBrowserSignInAvailable("conv_1")).toBeNull();
    answer(504, { detail: "host did not report Chrome browser setup within 15s" });
    expect(await chromeBrowserSignInAvailable("conv_1")).toBeNull();
  });

  it("reads which menu items the host offers", async () => {
    answer(200, {
      status: "idle",
      sign_in_available: true,
      copy_sign_ins_available: true,
      copy_all_sign_ins_available: true,
    });
    expect(await chromeBrowserMenuOptions("conv_1")).toEqual({
      signIn: true,
      copySignIns: true,
      copyAllSites: true,
    });
    // An older server or host doesn't say it can import every site: chosen sites only.
    answer(200, { status: "idle", copy_sign_ins_available: true });
    expect(await chromeBrowserMenuOptions("conv_1")).toEqual({
      signIn: false,
      copySignIns: true,
      copyAllSites: false,
    });
  });

  it("previews and copies sign-ins on the session's host", async () => {
    answer(200, { status: "ok", domains: ["example.com"], source_profile: "Work", copied: 0 });
    expect(await previewCopySignIns("conv 1")).toEqual({
      status: "ok",
      copied: 0,
      domains: ["example.com"],
      domainsCopied: [],
      domainsWithoutCookies: [],
      domainsRejected: [],
      skipped: 0,
      sourceProfile: "Work",
    });
    answer(200, {
      status: "ok",
      copied: 4,
      domains: ["example.com", "absent.test"],
      domains_without_cookies: ["absent.test"],
      domains_rejected: ["strict.test"],
      skipped: 1,
    });
    expect(await copySignIns("conv 1", ["example.com", "absent.test"])).toMatchObject({
      status: "ok",
      copied: 4,
      domainsWithoutCookies: ["absent.test"],
      domainsRejected: ["strict.test"],
      skipped: 1,
    });

    expect(vi.mocked(authenticatedFetch).mock.calls).toEqual([
      [
        "/v1/sessions/conv%201/resources/chrome_browser/copy_sign_ins",
        { method: "GET", retryRateLimited: false },
      ],
      [
        "/v1/sessions/conv%201/resources/chrome_browser/copy_sign_ins",
        {
          method: "POST",
          retryRateLimited: false,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ domains: ["example.com", "absent.test"] }),
        },
      ],
    ]);
  });

  it("reads a refused or failed copy", async () => {
    answer(502, { status: "failed", error: "Chrome stopped answering.", copied: 1, skipped: 0 });
    expect(await copySignIns("conv_1", ["example.com"])).toEqual({
      status: "failed",
      error: "Chrome stopped answering.",
      copied: 1,
      domains: [],
      domainsCopied: [],
      domainsWithoutCookies: [],
      domainsRejected: [],
      skipped: 0,
    });
    answer(409, { status: "refused", reason: "no_source", error: "No Chrome to copy from." });
    expect(await previewCopySignIns("conv_1")).toMatchObject({
      status: "refused",
      reason: "no_source",
    });
  });
});
