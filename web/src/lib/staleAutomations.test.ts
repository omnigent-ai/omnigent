import { describe, expect, it } from "vitest";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";
import {
  STALE_AUTOMATION_THRESHOLD_SECONDS,
  effectiveLastAccessAt,
  findStaleAutomations,
  formatUnaccessedSummary,
  isStaleAutomation,
  staleAutomationDismissToken,
} from "./staleAutomations";

const DAY = 24 * 60 * 60;
const NOW_SECONDS = 1_800_000_000;
const NOW = new Date(NOW_SECONDS * 1000);

function task(overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id: "st_1",
    name: "Nightly triage",
    prompt: "Triage",
    rrule: "FREQ=DAILY",
    ownerUserId: "alice",
    agentId: "ag_1",
    timezone: "UTC",
    createdAt: NOW_SECONDS - 365 * DAY,
    updatedAt: NOW_SECONDS - 365 * DAY,
    modelOverride: null,
    reasoningEffort: null,
    permissionMode: null,
    mcpServices: [],
    sessionMode: "new",
    sessionId: null,
    workspace: null,
    hostId: null,
    executionTarget: "connected_host",
    projectId: null,
    state: "active",
    lastRunAt: null,
    lastRunStatus: null,
    lastRunConversationId: null,
    nextRunAt: null,
    lastAccessedAt: NOW_SECONDS - 365 * DAY,
    viewerRole: "owner",
    ...overrides,
  };
}

describe("isStaleAutomation", () => {
  it("flips exactly at 14 days", () => {
    expect(STALE_AUTOMATION_THRESHOLD_SECONDS).toBe(14 * DAY);
    const justUnder = task({ lastAccessedAt: NOW_SECONDS - 14 * DAY + 1 });
    const exactly = task({ lastAccessedAt: NOW_SECONDS - 14 * DAY });
    expect(isStaleAutomation(justUnder, NOW)).toBe(false);
    expect(isStaleAutomation(exactly, NOW)).toBe(true);
  });

  it("never treats an untracked task as stale", () => {
    const untracked = task({ lastAccessedAt: undefined, createdAt: NOW_SECONDS - 365 * DAY });
    expect(isStaleAutomation(untracked, NOW)).toBe(false);
  });

  it("falls back to creation for a task never opened, ignoring updatedAt and lastRunAt", () => {
    const recentlyCreated = task({
      lastAccessedAt: null,
      createdAt: NOW_SECONDS - 3 * DAY,
      updatedAt: NOW_SECONDS - 20 * DAY,
      lastRunAt: NOW_SECONDS - 20 * DAY,
    });
    const oldCreation = task({
      lastAccessedAt: null,
      createdAt: NOW_SECONDS - 14 * DAY,
      updatedAt: NOW_SECONDS - 1,
      lastRunAt: NOW_SECONDS - 1,
    });
    expect(effectiveLastAccessAt(recentlyCreated)).toBe(NOW_SECONDS - 3 * DAY);
    expect(isStaleAutomation(recentlyCreated, NOW)).toBe(false);
    expect(isStaleAutomation(oldCreation, NOW)).toBe(true);
  });

  it.each(["paused", "completed", "deleted"])("ignores a %s automation", (state) => {
    expect(isStaleAutomation(task({ state: state as ScheduledTask["state"] }), NOW)).toBe(false);
  });

  it("ignores an automation shared with the viewer", () => {
    expect(isStaleAutomation(task({ viewerRole: "viewer" }), NOW)).toBe(false);
  });

  it("ignores a Factory-managed automation the owner cannot pause", () => {
    const managed = task({
      managedBy: {
        kind: "verified",
        provider: "jira",
        run_blocked_reason: null,
      } as unknown as ScheduledTask["managedBy"],
    });
    expect(isStaleAutomation(managed, NOW)).toBe(false);
  });

  it("ignores a managed automation whose ownership can't be verified", () => {
    expect(
      isStaleAutomation(
        task({ managedBy: { kind: "unverified" } as ScheduledTask["managedBy"] }),
        NOW,
      ),
    ).toBe(false);
  });
});

describe("findStaleAutomations", () => {
  it("sorts the least recently accessed first, breaking ties by name", () => {
    const tasks = [
      task({ id: "b", name: "Beta", lastAccessedAt: NOW_SECONDS - 30 * DAY }),
      task({ id: "a", name: "Alpha", lastAccessedAt: NOW_SECONDS - 20 * DAY }),
      task({ id: "c", name: "Aardvark", lastAccessedAt: NOW_SECONDS - 30 * DAY }),
      task({ id: "fresh", name: "Fresh", lastAccessedAt: NOW_SECONDS - DAY }),
    ];
    expect(findStaleAutomations(tasks, NOW).map((t) => t.id)).toEqual(["c", "b", "a"]);
  });

  it("returns an empty list when nothing is stale", () => {
    expect(findStaleAutomations([task({ lastAccessedAt: NOW_SECONDS })], NOW)).toEqual([]);
  });
});

describe("staleAutomationDismissToken", () => {
  it("changes when the automation is accessed again, so it can reappear once stale", () => {
    const first = staleAutomationDismissToken(task({ lastAccessedAt: NOW_SECONDS - 30 * DAY }));
    const accessed = staleAutomationDismissToken(task({ lastAccessedAt: NOW_SECONDS - DAY }));
    expect(first).toBe(`st_1:${NOW_SECONDS - 30 * DAY}`);
    expect(accessed).not.toBe(first);
  });

  it("uses creation time for a never-opened automation", () => {
    expect(
      staleAutomationDismissToken(task({ lastAccessedAt: null, createdAt: NOW_SECONDS - 99 })),
    ).toBe(`st_1:${NOW_SECONDS - 99}`);
  });
});

describe("formatUnaccessedSummary", () => {
  it.each([
    [14, "2 weeks"],
    [20, "2 weeks"],
    [21, "3 weeks"],
    [59, "8 weeks"],
    [60, "2 months"],
    [400, "13 months"],
  ])("reads %i days as %s", (days, expected) => {
    const summary = formatUnaccessedSummary(
      task({ lastAccessedAt: NOW_SECONDS - days * DAY }),
      NOW,
    );
    expect(summary).toBe(`Last accessed ${expected} ago`);
  });

  it("says never accessed and gives the creation age", () => {
    const summary = formatUnaccessedSummary(
      task({ lastAccessedAt: null, createdAt: NOW_SECONDS - 14 * DAY }),
      NOW,
    );
    expect(summary).toBe("No access recorded · created 2 weeks ago");
  });
});
