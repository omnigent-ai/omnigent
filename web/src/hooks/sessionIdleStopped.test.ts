// Truth table for the sidebar's idle-stopped row check: runner down + host up,
// ranked behind the cold-boot startup grace, with no per-row request.
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  idleStoppedGraceEndsAt,
  isSessionIdleStopped,
  markRunnerOnline,
  resetRunnerEverOnlineForTests,
} from "@/hooks/sessionIdleStopped";
import { IMPORT_SOURCE_LABEL_KEY, STARTING_GRACE_S } from "@/hooks/useSessionLiveness";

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

function secondsAgo(seconds: number, now: number): number {
  return Math.floor(now / 1000) - seconds;
}

beforeEach(() => {
  resetRunnerEverOnlineForTests();
});

afterEach(() => {
  resetRunnerEverOnlineForTests();
});

describe("isSessionIdleStopped", () => {
  it("is true only for a runner-down row whose host is up and isn't an import", () => {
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
  });

  it("suppresses a never-observed runner during the startup grace and shows after it", () => {
    const now = Date.now();
    expect(isSessionIdleStopped(row({ created_at: secondsAgo(10, now) }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ created_at: secondsAgo(60, now) }), now)).toBe(true);
  });

  it("bypasses the grace once the runner was seen online and dropped", () => {
    markRunnerOnline("conv_a");
    const now = Date.now();
    expect(isSessionIdleStopped(row({ created_at: secondsAgo(10, now) }), now)).toBe(true);
  });

  it("stays quiet for a row without a usable created_at until the runner registers once", () => {
    const now = Date.now();
    expect(isSessionIdleStopped(row({ created_at: 0 }), now)).toBe(false);
    expect(isSessionIdleStopped(row({ created_at: undefined }), now)).toBe(false);
    markRunnerOnline("conv_a");
    expect(isSessionIdleStopped(row({ created_at: 0 }), now)).toBe(true);
  });
});

describe("idleStoppedGraceEndsAt", () => {
  it("reports the candidate row's grace end in epoch ms and nothing pending otherwise", () => {
    const now = Date.now();
    const createdAt = secondsAgo(10, now);
    expect(idleStoppedGraceEndsAt(row({ created_at: createdAt }))).toBe(
      (createdAt + STARTING_GRACE_S) * 1000,
    );
    // A runner seen online has no grace; neither does a non-candidate row.
    markRunnerOnline("conv_a");
    expect(idleStoppedGraceEndsAt(row({ created_at: createdAt }))).toBe(0);
    expect(idleStoppedGraceEndsAt(row({ host_online: false }))).toBe(0);
    // Without a usable created_at the row can't be timed.
    expect(idleStoppedGraceEndsAt(row({ created_at: 0 }))).toBe(0);
  });
});
