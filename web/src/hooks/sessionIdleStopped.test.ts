// Truth table for the sidebar's idle-stopped row check: runner down + host up,
// ranked behind the cold-boot startup grace, with no per-row request.
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  isSessionIdleStopped,
  markRunnerOnline,
  resetRunnerEverOnlineForTests,
} from "@/hooks/sessionIdleStopped";
import { IMPORT_SOURCE_LABEL_KEY } from "@/hooks/useSessionLiveness";

const OLD_CREATED_AT = 1_700_000_000;

function row(overrides: Record<string, unknown> = {}) {
  return {
    id: "conv_a",
    runner_online: false,
    host_online: true,
    created_at: OLD_CREATED_AT,
    labels: {},
    ...overrides,
  };
}

beforeEach(() => {
  resetRunnerEverOnlineForTests();
});

afterEach(() => {
  resetRunnerEverOnlineForTests();
});

describe("isSessionIdleStopped", () => {
  it("is true for a runner-down, host-up row created outside the startup grace", () => {
    expect(isSessionIdleStopped(row())).toBe(true);
  });

  it("is false while the runner is online", () => {
    expect(isSessionIdleStopped(row({ runner_online: true }))).toBe(false);
  });

  it("is false while liveness is unobserved", () => {
    expect(isSessionIdleStopped(row({ runner_online: undefined }))).toBe(false);
    expect(isSessionIdleStopped(row({ host_online: undefined }))).toBe(false);
  });

  it("is false when the host is down or the session has no host", () => {
    expect(isSessionIdleStopped(row({ host_online: false }))).toBe(false);
    expect(isSessionIdleStopped(row({ host_online: null }))).toBe(false);
  });

  it("is false for an imported transcript, whose row can read offline while host-bound", () => {
    expect(isSessionIdleStopped(row({ labels: { [IMPORT_SOURCE_LABEL_KEY]: "1" } }))).toBe(false);
  });

  it("waits out the startup grace for a runner never seen online", () => {
    const fresh = Math.floor(Date.now() / 1000) - 10;
    expect(isSessionIdleStopped(row({ created_at: fresh }))).toBe(false);
  });

  it("shows once the grace lapses without the runner ever registering", () => {
    const stale = Math.floor(Date.now() / 1000) - 60;
    expect(isSessionIdleStopped(row({ created_at: stale }))).toBe(true);
  });

  it("shows inside the grace once the runner was seen online and dropped", () => {
    markRunnerOnline("conv_a");
    const fresh = (Math.floor(Date.now() / 1000) - 10) * 1000;
    expect(isSessionIdleStopped(row({ created_at: fresh }))).toBe(true);
  });

  it("stays quiet for a row without a usable created_at until the runner registers once", () => {
    expect(isSessionIdleStopped(row({ created_at: 0 }))).toBe(false);
    expect(isSessionIdleStopped(row({ created_at: undefined }))).toBe(false);
    markRunnerOnline("conv_a");
    expect(isSessionIdleStopped(row({ created_at: 0 }))).toBe(true);
  });
});
