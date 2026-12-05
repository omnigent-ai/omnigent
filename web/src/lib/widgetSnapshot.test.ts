import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";
import type { JournalEntry } from "@/lib/sessionJournal";
import {
  buildWidgetSnapshot,
  WIDGET_PLAN_SESSION_LIMIT,
  WIDGET_SESSION_LIMIT,
  WIDGET_SNAPSHOT_VERSION,
  widgetPlan,
  widgetPlanSessionIds,
  widgetSessionState,
} from "./widgetSnapshot";

function conv(id: string, overrides: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 100,
    labels: {},
    permission_level: null,
    status: "idle",
    ...overrides,
  };
}

function automation(id: string, overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id,
    name: id,
    state: "active",
    nextRunAt: null,
    lastRunAt: null,
    lastRunStatus: null,
    lastRunConversationId: null,
    ...overrides,
  } as ScheduledTask;
}

let position = 0;
function entry(kind: JournalEntry["kind"], content: Record<string, unknown>, step?: string) {
  position += 1;
  return {
    id: `je_${position}`,
    position,
    created_at: position,
    scheduled_task_run_id: null,
    step: step ?? null,
    author: { type: "agent" },
    kind,
    content,
  } as JournalEntry;
}

const never = () => false;

describe("widgetSessionState", () => {
  it("puts a waiting prompt ahead of a running turn", () => {
    expect(
      widgetSessionState(conv("a", { status: "running", pending_elicitations_count: 1 }), false),
    ).toBe("needs_input");
    expect(
      widgetSessionState(conv("a", { status: "running", blocked_on: "permission prompt" }), false),
    ).toBe("needs_input");
  });

  it("counts background work as running and keeps failed and unread apart", () => {
    expect(widgetSessionState(conv("a", { background_work_running: true }), true)).toBe("running");
    expect(widgetSessionState(conv("a", { status: "failed" }), true)).toBe("failed");
    expect(widgetSessionState(conv("a"), true)).toBe("unread");
    expect(widgetSessionState(conv("a"), false)).toBe("idle");
  });
});

describe("widgetPlan", () => {
  it("summarizes the current plan's steps as the Tasks tab shows them", () => {
    const entries = [
      entry("plan", {
        name: "Ship widgets",
        version: 1,
        steps: [
          { id: "a", name: "Explore", depends_on: [] },
          { id: "b", name: "Build", depends_on: ["a"] },
          { id: "c", name: "Review", depends_on: ["b"] },
        ],
      }),
      entry("status", { status: "done", text: "ok" }, "a"),
      entry("status", { status: "started" }, "b"),
    ];
    expect(widgetPlan(entries, true, false)).toEqual({
      name: "Ship widgets",
      finished: 1,
      total: 3,
      steps: [
        { name: "Explore", state: "done" },
        { name: "Build", state: "running" },
        { name: "Review", state: "waiting" },
      ],
    });
    expect(widgetPlan(entries, false, true)?.steps[1].state).toBe("needs_input");
  });

  it("keeps the steps around the current one in a long plan", () => {
    const steps = Array.from({ length: 20 }, (_, index) => ({
      id: `s${index}`,
      name: `Step ${index}`,
      depends_on: [],
    }));
    const entries = [
      entry("plan", { name: "Long", steps }),
      ...steps.slice(0, 13).map((step) => entry("status", { status: "done" }, step.id)),
      entry("status", { status: "started" }, "s13"),
    ];
    const summary = widgetPlan(entries, true, false);
    expect(summary?.finished).toBe(13);
    expect(summary?.total).toBe(20);
    expect(summary?.steps).toHaveLength(12);
    expect(summary?.steps[0].name).toBe("Step 8");
    expect(summary?.steps.find((step) => step.state === "running")?.name).toBe("Step 13");
  });

  it("centers a long plan on its running step even when an earlier one is open", () => {
    const steps = Array.from({ length: 20 }, (_, index) => ({
      id: `p${index}`,
      name: `Par ${index}`,
      depends_on: [],
    }));
    const entries = [
      entry("plan", { name: "Parallel", steps }),
      entry("status", { status: "started" }, "p13"),
    ];
    const summary = widgetPlan(entries, true, false);
    expect(summary?.steps[0].state).not.toBe("running");
    expect(summary?.steps.some((step) => step.name === "Par 13" && step.state === "running")).toBe(
      true,
    );
  });

  it("is null for a session without tasks", () => {
    expect(widgetPlan([entry("note", { text: "hi" })], false, false)).toBeNull();
  });
});

describe("buildWidgetSnapshot", () => {
  it("ranks sessions by urgency, then recency, and skips archived ones", () => {
    const snapshot = buildWidgetSnapshot({
      conversations: [
        conv("idle-new", { updated_at: 900 }),
        conv("running", { status: "running", updated_at: 200 }),
        conv("waiting", { pending_elicitations_count: 2, updated_at: 100 }),
        conv("archived", { pending_elicitations_count: 1, archived: true }),
        conv("failed", { status: "failed", updated_at: 300 }),
      ],
      automations: [],
      journals: new Map(),
      isUnread: never,
      automationPages: false,
      nowMs: 1_700_000_000_500,
    });
    expect(snapshot.version).toBe(WIDGET_SNAPSHOT_VERSION);
    expect(snapshot.generatedAt).toBe(1_700_000_000);
    expect(snapshot.sessions.map((session) => session.id)).toEqual([
      "waiting",
      "running",
      "failed",
      "idle-new",
    ]);
    expect(snapshot.counts).toEqual({ needsInput: 1, running: 1, unread: 0, failedAutomations: 0 });
  });

  it("caps the list and clips long titles", () => {
    const many = Array.from({ length: WIDGET_SESSION_LIMIT + 5 }, (_, index) =>
      conv(`s${index}`, { title: "x".repeat(500) }),
    );
    const snapshot = buildWidgetSnapshot({
      conversations: many,
      automations: [],
      journals: new Map(),
      isUnread: never,
      automationPages: false,
      nowMs: 0,
    });
    expect(snapshot.sessions).toHaveLength(WIDGET_SESSION_LIMIT);
    expect(snapshot.sessions[0].title.length).toBeLessThanOrEqual(120);
  });

  it("orders automations by next run and leaves paused ones without one", () => {
    const snapshot = buildWidgetSnapshot({
      conversations: [],
      automations: [
        automation("later", { nextRunAt: "2026-12-03T09:00:00Z" }),
        automation("paused", { state: "paused", nextRunAt: "2026-12-02T00:00:00Z" }),
        automation("soon", {
          nextRunAt: "2026-12-02T18:00:00Z",
          lastRunStatus: "failed",
          lastRunAt: 1_764_600_000,
          lastRunConversationId: "conv_1",
        }),
      ],
      journals: new Map(),
      isUnread: never,
      automationPages: true,
      nowMs: 0,
    });
    expect(snapshot.automations.map((task) => task.id)).toEqual(["soon", "later", "paused"]);
    expect(snapshot.automations[0]).toMatchObject({
      nextRunAt: Date.parse("2026-12-02T18:00:00Z") / 1000,
      lastRunStatus: "failed",
      lastRunSessionId: "conv_1",
      paused: false,
    });
    expect(snapshot.automations[2]).toMatchObject({ nextRunAt: null, paused: true });
    expect(snapshot.counts.failedAutomations).toBe(1);
    expect(snapshot.automationPages).toBe(true);
  });

  it("attaches a plan only for sessions whose journal loaded", () => {
    const entries = [
      entry("plan", { name: "Plan", steps: [{ id: "a", name: "Only", depends_on: [] }] }),
    ];
    const snapshot = buildWidgetSnapshot({
      conversations: [conv("with"), conv("without")],
      automations: [],
      journals: new Map([["with", entries]]),
      isUnread: never,
      automationPages: false,
      nowMs: 0,
    });
    const byId = new Map(snapshot.sessions.map((session) => [session.id, session]));
    expect(byId.get("with")?.plan?.steps).toEqual([{ name: "Only", state: "ready" }]);
    expect(byId.get("without")?.plan).toBeNull();
  });
});

describe("widgetPlanSessionIds", () => {
  it("loads journals for the most urgent few sessions only", () => {
    const rows = Array.from({ length: WIDGET_PLAN_SESSION_LIMIT + 3 }, (_, index) =>
      conv(`s${index}`, { updated_at: index }),
    );
    rows.push(conv("waiting", { pending_elicitations_count: 1, updated_at: 0 }));
    const ids = widgetPlanSessionIds(rows, never);
    expect(ids).toHaveLength(WIDGET_PLAN_SESSION_LIMIT);
    expect(ids[0]).toBe("waiting");
  });
});
