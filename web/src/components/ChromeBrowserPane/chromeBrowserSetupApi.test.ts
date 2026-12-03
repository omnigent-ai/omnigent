import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import {
  cancelChromeBrowserSetup,
  getChromeBrowserSetup,
  resetChromeBrowser,
  startChromeBrowserSetup,
} from "./chromeBrowserSetupApi";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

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
      ["/v1/sessions/conv%201/resources/chrome_browser/setup", { method: "POST" }],
      ["/v1/sessions/conv%201/resources/chrome_browser/setup", { method: "GET" }],
      ["/v1/sessions/conv%201/resources/chrome_browser/setup/cancel", { method: "POST" }],
      ["/v1/sessions/conv%201/resources/chrome_browser/reset", { method: "POST" }],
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
    answer(403, { detail: "Only the session owner can do this." });

    expect(await resetChromeBrowser("conv_1")).toEqual({
      status: "error",
      error: "Only the session owner can do this.",
    });
  });

  it("says the server is unreachable when the request fails", async () => {
    vi.mocked(authenticatedFetch).mockRejectedValue(new TypeError("Failed to fetch"));

    expect(await startChromeBrowserSetup("conv_1")).toEqual({
      status: "error",
      error: "Couldn't reach the server. Try again.",
    });
  });
});
