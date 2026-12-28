// Truth table for the sidebar's idle-stopped row check. The startup-grace
// timing is exercised rendered, against the clock, in Sidebar.idleStopped.test.
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  isSessionIdleStopped,
  markRunnerOnline,
  resetRunnerEverOnlineForTests,
} from "@/hooks/sessionIdleStopped";
import { IMPORT_SOURCE_LABEL_KEY } from "@/hooks/useSessionLiveness";

function row(overrides: Record<string, unknown> = {}) {
  return {
    id: "conv_a",
    runner_online: false,
    host_online: true,
    created_at: 1_700_000_000,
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
  it("claims only a runner-down, host-up, non-imported row, past its grace or seen online", () => {
    const now = Date.now();
    expect(isSessionIdleStopped(row(), now)).toBe(true);
    // The runner- and host-liveness pairs the check must never claim.
    expect(isSessionIdleStopped(row({ runner_online: true }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ runner_online: undefined }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ host_online: undefined }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ host_online: false }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ host_online: null }), now)).toBe(false);
    // An imported transcript has no live runner anywhere.
    expect(isSessionIdleStopped(row({ labels: { [IMPORT_SOURCE_LABEL_KEY]: "1" } }), now)).toBe(
      false,
    );
    // Archiving deliberately stops the runner; that isn't an idle timeout.
    expect(isSessionIdleStopped(row({ archived: true }), now)).toBe(false);
    // A runner never observed online is cold boot, not idle-stopped, until the
    // startup grace lapses; a row without a usable created_at can't be timed.
    expect(isSessionIdleStopped(row({ created_at: Math.floor(now / 1000) - 10 }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ created_at: 0 }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ created_at: undefined }), now)).toBe(false);
    // A runner seen online bypasses the grace: its drop is a real stop.
    markRunnerOnline("conv_a");
    expect(isSessionIdleStopped(row({ created_at: Math.floor(now / 1000) - 10 }), now)).toBe(true);
    expect(isSessionIdleStopped(row({ created_at: 0 }), now)).toBe(true);
  });
});
