import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  AB_TESTER_EXPERIMENT_SCHEMA,
  AB_TESTER_GUIDE,
  AB_TESTER_HTML,
  AB_TESTER_PLAN_SCHEMA,
  AB_TESTER_PLAN_BUDGET,
  AB_TESTER_MAX_CADENCE_HOURS,
  AB_TESTER_RECORD_BUDGET,
  AB_TESTER_CHILD_RECORD_BUDGETS,
  AB_TESTER_RECORD_RESERVES,
  AB_TESTER_RECORD_BUDGET_HELPERS,
  AB_TESTER_SHUTDOWN_SCOPE_HELPERS,
  AB_TESTER_REVISION,
  AB_TESTER_SERIES_SCHEMA,
} from "./abTesterTemplate";
import { spaceTemplate } from "./spaceTemplates";
import { SPACE_INTERACTION_HELPERS, SPACE_KIT_HELPERS } from "./templateKit";
import {
  SERVER_SCHEMA_KEYWORDS,
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  type TemplateListener,
  type TemplateDoc,
} from "./templateTestKit";

const COLLECTIONS = ["experiments", "suggestions", "tasks", "series", "steps"] as const;
type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;
const PLAN = {
  revision: 1,
  summary: "Test compact result cards.",
  hypothesis: "Compact cards increase successful searches.",
  flag: {
    key: "compact_results_example",
    targeting: "Random eligible visitors",
    code: "Result cards",
  },
  variants: { control: "Current cards", treatment: "Compact cards" },
  success_metric: {
    name: "Successful searches",
    unit: "%",
    direction: "higher",
    mde: 1,
    how_measured: "Successful searches per assigned variant.",
  },
  guardrails: [
    {
      name: "Error rate",
      unit: "%",
      threshold: 0.5,
      breach_when: "above",
      how_measured: "Errors per request and variant.",
    },
  ],
  ramp: [1, 5, 25, 50].map((percentage) => ({
    percentage,
    min_hours: 24,
    min_sample_per_variant: 10000,
  })),
  decision_rule: "Use a predeclared fixed-horizon confidence interval; no early success decisions.",
  duration_days: 14,
  cadence_hours: 24,
  guardrail_action: "ask_first",
};
const PLANNED = { title: "Compact result cards", stage: "planned", plan: PLAN };
const RUNNING = {
  ...PLANNED,
  stage: "running",
  approved_plan: PLAN,
  owner_space_id: "app1",
  owner_session_id: "owner",
  approved_at: "2026-11-30T10:00:00Z",
  current_step: 0,
};
const TASK = {
  experiment_id: "e1",
  title: "Ramp to 5%",
  kind: "ramp",
  status: "needs_approval",
  ask: "Change compact_results_example from 1% to 5% for eligible visitors under plan 1?",
  asked_at: "2026-11-30T10:00:00Z",
  plan_revision: 1,
  step: 1,
};
const SERIES = {
  experiment_id: "e1",
  name: "Error rate",
  role: "guardrail",
  unit: "%",
  threshold: 0.5,
  breach_when: "above",
  points: [0, 1, 2].map((step) => ({
    at: "2026-11-30T10:00:00Z",
    control: 0.2,
    treatment: 0.25 + step * 0.01,
    control_n: 12000,
    treatment_n: 11000,
    step,
  })),
};

interface StorageWriteOptions {
  ifVersion?: string;
}
type CheckedReplace = (
  id: string,
  value: unknown,
  options?: StorageWriteOptions,
) => Promise<TemplateDoc>;
type ReplaceHook = (
  name: string,
  id: string,
  value: unknown,
  options: StorageWriteOptions | undefined,
  replace: CheckedReplace,
) => Promise<TemplateDoc>;

// The shared VM and recording store keep host mechanics out of the scenarios.
function startTester({
  preview = false,
  readOnly = false,
  deletionAware = false,
  versioned = false,
  replaceHook,
  progress,
  request,
}: {
  preview?: boolean;
  readOnly?: boolean;
  deletionAware?: boolean;
  versioned?: boolean;
  replaceHook?: ReplaceHook;
  progress?: (ids?: string[]) => Promise<{ items: unknown[] }>;
  request?: () => Promise<{ actionId: string }>;
} = {}) {
  const data = recordingCollections();
  const deleted = new Set<string>();
  const deletions: { collection: string; id: string }[] = [];
  const conflicts: { collection: string; id: string }[] = [];
  let revision = 1;
  const collection = (name: string) => {
    const inner = data.collection(name);
    if (!deletionAware && !versioned && !replaceHook) return inner;
    const checkedReplace: CheckedReplace = async (id, value, options) => {
      const current = deleted.has(name + "/" + id) ? null : await inner.get(id);
      if (versioned && options?.ifVersion && current?.version !== options.ifVersion) {
        conflicts.push({ collection: name, id });
        throw Object.assign(new Error("version conflict"), { code: "CONFLICT" });
      }
      const doc = await inner.replace(id, value);
      if (versioned) doc.version = "v" + ++revision;
      return doc;
    };
    return {
      ...inner,
      replace: (id: string, value: unknown, options?: StorageWriteOptions) =>
        replaceHook
          ? replaceHook(name, id, value, options, checkedReplace)
          : checkedReplace(id, value, options),
      get: (id: string) => (deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id)),
      list: async (options: { cursor?: string }) => {
        const page = await inner.list(options);
        return { ...page, items: page.items.filter((doc) => !deleted.has(name + "/" + doc.id)) };
      },
      delete: async (id: string, options?: { ifVersion?: string }) => {
        const current = await inner.get(id);
        if (options?.ifVersion && current?.version !== options.ifVersion)
          throw Object.assign(new Error("version conflict"), { code: "CONFLICT" });
        deleted.add(name + "/" + id);
        deletions.push({ collection: name, id });
        return { deleted: true };
      },
    };
  };
  const requests: {
    action: string;
    params: Record<string, unknown>;
    writesBefore: number;
    options?: { idempotencyKey?: string };
  }[] = [];
  const progressReads: (string[] | undefined)[] = [];
  const watches: { listener: TemplateListener; options?: { actionIds?: string[] } }[] = [];
  const client = {
    context: {
      app: { id: "app1", name: "A/B tester" },
      revisionId: "r1",
      viewer: { displayName: "viewer@example.com" },
      preview,
    },
    can: () => !readOnly,
    ui: { colorScheme: "light" },
    data: { collection },
    navigation: { openSession: () => Promise.resolve({ opened: true }) },
    agent: {
      progress: (ids?: string[]) => {
        progressReads.push(ids);
        return progress ? progress(ids) : Promise.resolve({ items: [] });
      },
      request: (
        action: string,
        params: Record<string, unknown>,
        options?: { idempotencyKey?: string },
      ) => {
        requests.push({ action, params, writesBefore: data.writes.length, options });
        return request ? request() : Promise.resolve({ actionId: "a" + requests.length });
      },
      watch: (listener: TemplateListener, options?: { actionIds?: string[] }) => {
        watches.push({ listener, options });
        return { dispose: () => undefined, refresh: () => undefined };
      },
    },
  };
  bootTemplatePage(AB_TESTER_HTML, client);
  const load = async (records: Records = {}) => {
    await waitFor(() => expect(COLLECTIONS.every((name) => data.listeners[name])).toBe(true));
    const seeded = await Promise.all(
      COLLECTIONS.map((name) =>
        Promise.all(
          Object.entries(records[name] || {}).map(([id, value]) =>
            collection(name).create(value, { id }),
          ),
        ),
      ),
    );
    data.writes.splice(0);
    COLLECTIONS.forEach((name, index) =>
      data.listeners[name]?.({ status: "live", items: seeded[index] }),
    );
    await waitFor(() => expect(document.body.textContent).not.toContain("Connecting…"));
    await waitFor(() => expect(document.body.textContent).not.toContain(" Loading…"));
  };
  const update = async (name: (typeof COLLECTIONS)[number], id: string, value: unknown) => {
    const doc = await collection(name).replace(id, value);
    data.listeners[name]?.({ status: "live", items: [doc] });
    return doc;
  };
  const finish = () =>
    watches[0]?.listener({
      status: "live",
      items: requests.map((r, index) => ({
        id: "a" + (index + 1),
        action: r.action,
        params: r.params,
        status: "done",
      })),
    });
  return {
    ...data,
    collection,
    deletions,
    conflicts,
    requests,
    progressReads,
    watches,
    load,
    update,
    finish,
  };
}
function button(text: string): HTMLButtonElement {
  const found = Array.from(document.querySelectorAll("button")).find(
    (node) => node.textContent === text,
  );
  expect(found, text).toBeDefined();
  return found!;
}
function fill(id: string, value: string) {
  const field = document.getElementById(id) as HTMLInputElement;
  expect(field, id).not.toBeNull();
  field.value = value;
  field.dispatchEvent(new Event("input", { bubbles: true }));
}
afterEach(async () => {
  document.body.replaceChildren();
  // Let the page's queued render see its document gone before the next VM boots.
  await new Promise((resolve) => {
    setTimeout(resolve, 30);
  });
});

// Kit candidate: schema-sized fixtures for bounded object, array, string and number schemas.
function schemaAsciiMaximum(schema: unknown): unknown {
  const value = schema as {
    type?: string;
    enum?: unknown[];
    properties?: Record<string, unknown>;
    items?: unknown;
    maxItems?: number;
    maxLength?: number;
    maximum?: number;
    minimum?: number;
    exclusiveMinimum?: number;
  };
  if (value.enum) return [...value.enum].sort((a, b) => jsonBytes(b) - jsonBytes(a))[0];
  if (value.type === "object")
    return Object.fromEntries(
      Object.entries(value.properties || {}).map(([key, child]) => [
        key,
        schemaAsciiMaximum(child),
      ]),
    );
  if (value.type === "array")
    return Array.from({ length: value.maxItems || 0 }, () => schemaAsciiMaximum(value.items));
  if (value.type === "string") return "x".repeat(value.maxLength || 0);
  if (value.type === "integer") {
    expect(value.maximum).toBeDefined();
    return value.maximum;
  }
  if (value.type === "number") {
    expect(value.maximum).toBeDefined();
    const candidates = [
      -0.0000010000000000000002,
      0.0000010000000000000002,
      1.0000000000000002,
      value.maximum!,
      value.maximum! * 0.9999999999999999,
    ].filter(
      (candidate) =>
        candidate <= value.maximum! &&
        (value.minimum === undefined || candidate >= value.minimum) &&
        (value.exclusiveMinimum === undefined || candidate > value.exclusiveMinimum),
    );
    return candidates.sort((a, b) => jsonBytes(b) - jsonBytes(a))[0];
  }
  throw new Error("Unsupported schema type " + value.type);
}
function schemaStringSlots(
  value: Record<string, unknown>,
  schema: unknown,
): [Record<string, unknown>, string, number][] {
  const fields = (
    schema as {
      properties: Record<
        string,
        { type?: string; enum?: unknown[]; maxLength?: number; items?: unknown }
      >;
    }
  ).properties;
  const slots: [Record<string, unknown>, string, number][] = [];
  for (const [key, field] of Object.entries(fields)) {
    if (field.type === "string" && !field.enum) slots.push([value, key, field.maxLength || 0]);
    if (field.type === "object")
      slots.push(...schemaStringSlots(value[key] as Record<string, unknown>, field));
    if (field.type === "array") {
      const items = value[key] as unknown[],
        itemSchema = field.items as { type?: string; enum?: unknown[]; maxLength?: number };
      items.forEach((item, index) => {
        if (itemSchema.type === "object")
          slots.push(...schemaStringSlots(item as Record<string, unknown>, field.items));
        else if (itemSchema.type === "string" && !itemSchema.enum)
          slots.push([
            items as unknown as Record<string, unknown>,
            String(index),
            itemSchema.maxLength || 0,
          ]);
      });
    }
  }
  return slots;
}

function budgetChecks() {
  return new Function(
    "jsonBytes",
    "PLAN_BUDGET",
    "RECORD_BUDGET",
    "RECORD_RESERVES",
    AB_TESTER_RECORD_BUDGET_HELPERS + ";return { recordBudgetIssue, childRecordBudgetIssue };",
  )(jsonBytes, AB_TESTER_PLAN_BUDGET, AB_TESTER_RECORD_BUDGET, AB_TESTER_RECORD_RESERVES) as {
    recordBudgetIssue: (value: Record<string, unknown>) => string;
    childRecordBudgetIssue: (name: string, value: Record<string, unknown>) => string;
  };
}
function fillSerializedRecord(
  value: Record<string, unknown>,
  budget: number,
  slots: [Record<string, unknown>, string, number][],
) {
  for (const [holder, key, cap] of slots) {
    if (jsonBytes(value) >= budget) break;
    holder[key] = "";
    const room = Math.min(budget - jsonBytes(value), cap * 4);
    holder[key] = String.fromCodePoint(0x10000).repeat(Math.floor(room / 4)) + "x".repeat(room % 4);
  }
  expect(jsonBytes(value)).toBe(budget);
}

const action = (name: string) => AB_TESTER_REVISION.actions!.find((entry) => entry.name === name)!;

describe("A/B tester revision contract", () => {
  it("preserves real newlines and Markdown headings", () => {
    expect(AB_TESTER_GUIDE).toContain("\n\n## Single-owner A/B test\n");
    expect(AB_TESTER_GUIDE).not.toContain("\\n");
    expect(
      AB_TESTER_GUIDE.split("\n").filter((line) => line.startsWith("## ")).length,
    ).toBeGreaterThanOrEqual(8);
  });

  it("keeps steady-state page polling within the bridge request budget", () => {
    const minute = 60000;
    const poll = /const POLL_INTERVAL_MS = \{([^}]*)\}/.exec(AB_TESTER_HTML)?.[1] || "";
    const intervals = Object.fromEntries(
      [...poll.matchAll(/(\w+): (\d+)/g)].map((match) => [match[1], Number(match[2])]),
    );
    expect(Object.keys(intervals).sort()).toEqual([...COLLECTIONS].sort());
    const walk = Number(/const WALK_EVERY_MS = (\d+)/.exec(AB_TESTER_HTML)?.[1]);
    expect(Number.isFinite(walk)).toBe(true);
    expect(walk).toBeGreaterThan(0);
    for (const interval of Object.values(intervals)) {
      expect(Number.isFinite(interval)).toBe(true);
      expect(interval).toBeGreaterThan(0);
    }
    expect(AB_TESTER_HTML).toContain("intervalMs: POLL_INTERVAL_MS[name]");
    expect(AB_TESTER_HTML).toContain(
      "walkEveryMs: WALK_EVERY_MS, walkDelayMs: index * WALK_STAGGER_MS",
    );
    const extraPages = Number(/var MAX_EXTRA_PAGES = (\d+)/.exec(SPACE_KIT_HELPERS)?.[1]);
    const batchSize = Number(/i \+= (\d+)/.exec(SPACE_INTERACTION_HELPERS)?.[1]);
    // Configuration guard only: excludes recreated-watch polls and boundary-crossing walk bursts.
    const progressIntervals = [...SPACE_INTERACTION_HELPERS.matchAll(/intervalMs: (\d+)/g)].map(
      (match) => Number(match[1]),
    );
    expect(progressIntervals.length).toBeGreaterThan(0);
    const fastestProgressInterval = Math.min(...progressIntervals);
    expect(Number.isFinite(fastestProgressInterval)).toBe(true);
    expect(fastestProgressInterval).toBeGreaterThan(0);
    // The server's followed-open-action cap bounds the steady-state tracked progress batches.
    const maxOpen = Number(
      /MAX_OPEN_ACTIONS = (\d+)/.exec(readFileSync("../omnigent/spaces/service.py", "utf8"))?.[1],
    );
    expect(maxOpen).toBe(10);
    expect(batchSize).toBeGreaterThan(0);
    expect(batchSize).toBeLessThanOrEqual(20);
    const firstPages = Object.values(intervals).reduce(
      (sum, interval) => sum + minute / interval,
      0,
    );
    const continuationPages = COLLECTIONS.length * (minute / walk) * extraPages;
    const progress = (1 + Math.ceil(maxOpen / batchSize)) * (minute / fastestProgressInterval);
    expect(firstPages + continuationPages + progress).toBeLessThanOrEqual(180);
  });

  it("registers a complete gallery entry", () => {
    const template = spaceTemplate("ab-tester");
    expect(template?.name).toBe("A/B tester");
    expect(template?.revision).toBe(AB_TESTER_REVISION);
    expect(template?.shows).toHaveLength(4);
    expect(template?.suggestions.length).toBeGreaterThan(0);
  });

  it("uses only server schema keywords and stays within revision limits", () => {
    for (const schema of Object.values(AB_TESTER_REVISION.collections!)) {
      expect([...schemaKeywords(schema)].filter((key) => !SERVER_SCHEMA_KEYWORDS.has(key))).toEqual(
        [],
      );
    }
    expect(jsonBytes(AB_TESTER_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    expect(new TextEncoder().encode(AB_TESTER_HTML).length).toBeLessThan(1024 * 1024);
    expect(new TextEncoder().encode(AB_TESTER_GUIDE).length).toBeLessThanOrEqual(16 * 1024);
    const actions = AB_TESTER_REVISION.actions!;
    expect(actions.length).toBeLessThanOrEqual(16);
    expect(new Set(actions.map((entry) => entry.name)).size).toBe(actions.length);
    for (const entry of actions) {
      expect(entry.description.length).toBeLessThanOrEqual(2000);
      expect(
        [...schemaKeywords(entry.params)].filter((key) => !SERVER_SCHEMA_KEYWORDS.has(key)),
      ).toEqual([]);
    }
    expect(AB_TESTER_REVISION.capabilities).toEqual(["data.read", "data.write"]);
    for (const match of AB_TESTER_HTML.matchAll(/act\([^,]+, "([^"]+)"/g)) {
      expect(actions.some((entry) => entry.name === match[1])).toBe(true);
    }
  });

  it("defaults to ask_first in both draft and approved plan schemas", () => {
    expect(AB_TESTER_PLAN_SCHEMA.properties.guardrail_action).toEqual({
      type: "string",
      enum: ["ask_first", "stop_automatically"],
      default: "ask_first",
    });
    expect(AB_TESTER_EXPERIMENT_SCHEMA.properties.plan).toBe(AB_TESTER_PLAN_SCHEMA);
    expect(AB_TESTER_EXPERIMENT_SCHEMA.properties.approved_plan).toBe(AB_TESTER_PLAN_SCHEMA);
    expect(AB_TESTER_PLAN_SCHEMA.properties.cadence_hours.default).toBe(24);
  });

  it("honors automatic stops only from the exact Go-approved plan", () => {
    expect(AB_TESTER_GUIDE).toContain("Only the person can choose stop_automatically");
    expect(AB_TESTER_GUIDE).toContain(
      "Honor stop_automatically ONLY from approved_plan.guardrail_action",
    );
    expect(AB_TESTER_GUIDE).toContain("approved_plan.revision equals plan.revision");
    expect(AB_TESTER_GUIDE).toContain("Never use plan.guardrail_action alone");
    expect(AB_TESTER_GUIDE).toContain("no monitoring or automatic stop uses a pending revision");
    expect(AB_TESTER_GUIDE).toContain("deep copy of that exact plan in approved_plan");
    expect(action("start_experiment").params?.required).toEqual(["experiment_id", "plan_revision"]);
    expect(action("start_experiment").description).toContain("params.note");
    expect(action("revise_plan").description).toContain("Increment plan.revision");
    expect(action("check_experiment").description).toContain(
      "ONLY from approved_plan.guardrail_action",
    );
  });

  it("forbids every other flag change without an approved task", () => {
    expect(AB_TESTER_GUIDE).toContain(
      "No other flag change is allowed without an approved needs_approval task",
    );
    expect(AB_TESTER_GUIDE).toContain(
      "first allocation, each ramp, non-shutdown reductions, restarts, 100% and removal all wait",
    );
    expect(AB_TESTER_GUIDE).toContain("answer and reject never authorize it");
    expect(AB_TESTER_GUIDE).toContain("Go approves the plan, not a ramp");
    expect(AB_TESTER_GUIDE).toContain("The flag stays where it is until the person approves");
    expect(AB_TESTER_GUIDE).toContain("A guardrail breach invalidates outstanding ramp approvals");
    expect(AB_TESTER_GUIDE).toContain("Claim a waiting task running with if_version");
  });

  it("checks connected tools and sample feasibility read-only, guardrails first", () => {
    expect(AB_TESTER_GUIDE).toContain("rough power or sample-size estimate");
    expect(AB_TESTER_GUIDE).toContain("success and EVERY guardrail metric readable per variant");
    expect(AB_TESTER_GUIDE).toContain("code can ship behind the flag");
    expect(AB_TESTER_GUIDE).toContain("Evaluate guardrails FIRST");
    expect(AB_TESTER_GUIDE).toContain("BOTH variants' achieved samples");
    expect(AB_TESTER_GUIDE).toContain("inconclusive");
    expect(AB_TESTER_GUIDE).toContain(
      "effect in success-metric units with lower/upper uncertainty interval",
    );
  });

  it("owns a durable daily check and a separate hourly stall timer", () => {
    expect(AB_TESTER_GUIDE).toContain("Default cadence is daily (86400 seconds)");
    expect(AB_TESTER_GUIDE).toContain("Timers persist only for top-level sessions");
    expect(AB_TESTER_GUIDE).toContain("refuses intervals below 120 seconds");
    expect(AB_TESTER_GUIDE).toContain("durable is false");
    expect(AB_TESTER_GUIDE).toContain("Pause and Stop cancel BOTH");
    expect(AB_TESTER_GUIDE).toContain("`seconds` 3600, `repeat` true");
    expect(AB_TESTER_GUIDE).toContain("Never message the source loop or cancel its timers");
    expect(AB_TESTER_GUIDE).toContain("Retain approved_plan for shutdown scope");
    expect(AB_TESTER_GUIDE).toContain("sys_session_send only reaches direct children");
  });

  it("bounds one experiment, metric points, ramp history and retained tasks", () => {
    expect(AB_TESTER_REVISION.constraints).toContainEqual(
      expect.objectContaining({ collection: "experiments", kind: "max_records", max: 1 }),
    );
    expect(AB_TESTER_REVISION.constraints).toContainEqual(
      expect.objectContaining({ collection: "steps", kind: "max_records", max: 8 }),
    );
    expect(AB_TESTER_REVISION.constraints).toContainEqual(
      expect.objectContaining({
        collection: "tasks",
        max: 40,
        where: { status: "needs_approval" },
      }),
    );
    expect(AB_TESTER_REVISION.constraints).toContainEqual(
      expect.objectContaining({ collection: "tasks", max: 100 }),
    );
    expect(AB_TESTER_SERIES_SCHEMA.properties.points.maxItems).toBe(120);
    for (const collection of ["tasks", "series", "steps"])
      expect(AB_TESTER_REVISION.constraints).toContainEqual(
        expect.objectContaining({
          collection,
          field: "experiment_id",
          target: "experiments",
          on_delete: "cascade",
        }),
      );
    expect(AB_TESTER_GUIDE).toContain("26,624 bytes");
    expect(
      jsonBytes({ ...RUNNING, feedback: [{ text: "Example plan approved", kind: "go" }] }),
    ).toBeLessThan(26624);
    expect(
      jsonBytes({
        experiment_id: "e1",
        plan_revision: 1,
        note: "x".repeat(4000),
        request_id: "request-example",
      }),
    ).toBeLessThanOrEqual(8064);
    const checks = budgetChecks(),
      childBudgets = AB_TESTER_CHILD_RECORD_BUDGETS;
    const points = Array.from(
      { length: AB_TESTER_SERIES_SCHEMA.properties.points.maxItems },
      (_, index) => ({
        ...SERIES.points[0],
        at: new Date(Date.UTC(2026, 0, 1) + index * 86400000).toISOString(),
        step: Math.floor(index / 15),
        label: "",
        note: "",
      }),
    );
    const series = { ...SERIES, points };
    fillSerializedRecord(
      series,
      childBudgets.series,
      points.flatMap(
        (point) =>
          [
            [point, "label", 200],
            [point, "note", 300],
          ] as [Record<string, unknown>, string, number][],
      ),
    );
    expect(checks.childRecordBudgetIssue("series", series)).toBe("");
    const newest = { ...series.points.at(-1)! };
    const overSeries = {
      ...series,
      points: series.points.map((point, index) =>
        index === points.length - 1 ? { ...point, note: point.note + "x" } : point,
      ),
    };
    expect(jsonBytes(overSeries)).toBe(childBudgets.series + 1);
    expect(checks.childRecordBudgetIssue("series", overSeries)).toContain(
      "keeping the newest observation",
    );
    expect(series.points.at(-1)).toEqual(newest);
    const pendingTask = { ...TASK, detail: "", result: "" };
    fillSerializedRecord(pendingTask, childBudgets.task_before_response, [
      [pendingTask, "detail", 4000],
      [pendingTask, "result", 4000],
    ]);
    expect(checks.childRecordBudgetIssue("tasks", pendingTask)).toBe("");
    expect(
      checks.childRecordBudgetIssue("tasks", { ...pendingTask, result: pendingTask.result + "x" }),
    ).toContain("Task exceeds");
    const answeredTask = { ...pendingTask, response: { decision: "answer", text: "" } };
    fillSerializedRecord(answeredTask, childBudgets.tasks, [
      [answeredTask, "result", 4000],
      [answeredTask.response, "text", 4000],
    ]);
    expect(checks.childRecordBudgetIssue("tasks", answeredTask)).toBe("");
    expect(jsonBytes({ ...answeredTask, result: answeredTask.result + "x" })).toBe(
      childBudgets.tasks + 1,
    );
    expect(
      checks.childRecordBudgetIssue("tasks", {
        ...answeredTask,
        result: answeredTask.result + "x",
      }),
    ).toContain("fresh asked_at and approval");
    expect(AB_TESTER_GUIDE).toContain("series/tasks 26,624 bytes; tasks before response 20,480");
    expect(AB_TESTER_GUIDE).toContain("preserving the newest observation");
  });
});

describe("A/B tester page", () => {
  it("boots the preview with synthetic running state, paired charts and controls off", async () => {
    const app = startTester({ preview: true });
    await app.load();
    await waitFor(() => expect(document.body.textContent).toContain("Example A/B test."));
    expect(document.body.textContent).toContain("Made-up data");
    expect(document.body.textContent).toContain("Ramp-step history");
    expect(document.querySelectorAll("[data-chart]")).toHaveLength(4);
    expect(document.body.textContent).toContain("Threshold");
    expect(button("Pause").disabled).toBe(true);
    expect(button("Approve").disabled).toBe(true);
    expect(app.writes).toEqual([]);
    expect(app.requests).toEqual([]);
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "Ask me first",
    );
  });

  it("shows the example without saving it, and returns to target selection", async () => {
    const app = startTester();
    await app.load();
    button("See an example A/B test").click();
    await waitFor(() => expect(document.body.textContent).toContain("Example A/B test."));
    button("Back to picking a change").click();
    await waitFor(() => expect(document.body.textContent).toContain("What change should we test?"));
    expect(app.requests).toEqual([]);
    expect(app.writes).toEqual([]);
  });

  it("creates one named experiment and requests its read-only evaluation", async () => {
    const app = startTester();
    await app.load();
    fill("own-title", "Compact result cards");
    fill("own-desc", "Test result density behind a feature flag.");
    button("Test this change").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0]).toMatchObject({
      action: "evaluate_experiment",
      params: { experiment_id: expect.any(String) },
    });
    expect(app.writes[0]).toEqual({
      collection: "experiments",
      op: "create",
      id: app.requests[0].params.experiment_id,
      value: {
        title: "Compact result cards",
        stage: "new",
        source: "user",
        description: "Test result density behind a feature flag.",
        updated_at: expect.any(String),
      },
    });
    expect(app.requests[0].params.plan_revision).toBe(0);
  });

  it("copies only declared suggestion fields into the experiment", async () => {
    const suggestion = {
      title: "Search density",
      description: "A synthetic candidate",
      status: "open",
      evidence: [{ title: "Result card benchmark", note: "A local win needs a production test." }],
    };
    const app = startTester();
    await app.load({ suggestions: { s1: suggestion } });
    button("Test this").click();
    await waitFor(() => expect(app.writes).toHaveLength(2));
    expect(app.writes[0].value).toEqual({
      title: suggestion.title,
      description: suggestion.description,
      evidence: suggestion.evidence,
      stage: "new",
      source: "suggested",
      updated_at: expect.any(String),
    });
    expect(app.writes[1].value).toEqual({
      ...suggestion,
      status: "picked",
      updated_at: expect.any(String),
    });
  });

  it("dismisses only suggestions still eligible after a fresh read", async () => {
    const suggestion = { title: "Search density", status: "open" };
    const app = startTester();
    await app.load({ suggestions: { s1: suggestion } });
    const dismiss = button("Dismiss");
    await app.collection("suggestions").replace("s1", { ...suggestion, status: "picked" });
    app.writes.splice(0);
    dismiss.click();
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });
    expect(app.writes).toEqual([]);
  });

  it("does not silently omit missing plan revisions on Go or Revise", async () => {
    const { revision: _missing, ...incomplete } = PLAN;
    const app = startTester();
    await app.load({ experiments: { e1: { ...PLANNED, plan: incomplete } } });
    button("Go: approve this plan").click();
    await waitFor(() => expect(document.body.textContent).toContain("plan has no valid revision"));
    fill("fb-plan", "Use ask_first");
    button("Revise plan with feedback").click();
    await waitFor(() => expect(document.body.textContent).toContain("plan has no valid revision"));
    expect(app.requests).toEqual([]);
    expect(app.writes).toEqual([]);
  });

  it("binds re-evaluation to the existing plan revision", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: { ...PLANNED, stage: "not_feasible" } } });
    button("Re-evaluate").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).toMatchObject({ experiment_id: "e1", plan_revision: 1 });
    expect(action("evaluate_experiment").params?.required).toEqual([
      "experiment_id",
      "plan_revision",
    ]);
    expect(action("evaluate_experiment").description).toContain("missing or stale bindings refuse");
  });

  it("keeps the last target when an empty reconnecting snapshot arrives", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    app.listeners.experiments({ status: "reconnecting", items: [] });
    await waitFor(() => expect(document.getElementById("conn")?.textContent).toBe("Reconnecting…"));
    expect(document.body.textContent).toContain("Compact result cards");
    expect(document.body.textContent).not.toContain("What change should we test?");
  });

  it("does not deadlock pre-start controls after an uncertain scan", async () => {
    let calls = 0;
    const app = startTester({
      request: () =>
        ++calls === 1
          ? Promise.reject(
              Object.assign(new Error("Scan receipt lost"), { operationId: "scan-original" }),
            )
          : Promise.resolve({ actionId: "a2" }),
    });
    await app.load();
    button("Scan recent sessions").click();
    await waitFor(() => expect(document.body.textContent).toContain("Scan receipt lost"));
    fill("own-title", "Synthetic target");
    button("Test this change").click();
    await waitFor(() => expect(app.requests).toHaveLength(2));
    expect(app.requests[1].action).toBe("evaluate_experiment");
    app.finish();
    await waitFor(() => expect(button("Evaluate feasibility").disabled).toBe(false));
  });

  it("discard restores picked suggestions to saved, not the open cap", async () => {
    const suggestion = { title: "Synthetic candidate", status: "picked" };
    const app = startTester({ deletionAware: true });
    await app.load({ experiments: { e1: PLANNED }, suggestions: { s1: suggestion } });
    button("Pick a different target").click();
    await waitFor(() => expect(document.body.textContent).toContain("Discard this target"));
    button("Discard").click();
    await waitFor(() => expect(app.writes).toHaveLength(1));
    expect(app.deletions).toEqual([{ collection: "experiments", id: "e1" }]);
    expect(await app.collection("experiments").get("e1")).toBeNull();
    expect(app.writes[0].value).toEqual({
      ...suggestion,
      status: "saved",
      updated_at: expect.any(String),
    });
  });

  it("sends the scan hint through a declared action", async () => {
    const app = startTester();
    await app.load();
    fill("scan-hint", "Search ranking");
    button("Scan recent sessions").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0]).toMatchObject({
      action: "scan_sessions",
      params: { hint: "Search ranking" },
      writesBefore: 0,
    });
  });

  it("shows ask_first when the draft setting is absent", async () => {
    const { guardrail_action: _removed, ...withoutSetting } = PLAN;
    const app = startTester();
    await app.load({ experiments: { e1: { ...PLANNED, plan: withoutSetting } } });
    expect(document.querySelector("[data-safety='draft']")?.textContent).toContain("Ask me first");
    expect(document.body.textContent).toContain(
      "The agent pauses and asks before turning the flag off",
    );
  });

  it("Go binds the current revision and requests before saving feedback", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    button("Go: approve this plan").click();
    await waitFor(() => expect(app.writes).toHaveLength(1));
    expect(app.requests[0]).toMatchObject({
      action: "start_experiment",
      writesBefore: 0,
      params: {
        experiment_id: "e1",
        plan_revision: 1,
        request_id: expect.any(String),
      },
    });
    expect(app.requests[0].params).not.toHaveProperty("guardrail_action");
    expect(app.writes[0].value).toEqual({
      ...PLANNED,
      updated_at: expect.any(String),
      feedback: [
        {
          text: "Go",
          kind: "go",
          at: expect.any(String),
          by: "viewer@example.com",
        },
      ],
    });
    expect(app.writes[0].value).not.toHaveProperty("approved_plan");
  });

  it("retries a definite request refusal without writing approval first", async () => {
    let calls = 0;
    const app = startTester({
      request: () =>
        ++calls === 1
          ? Promise.reject(Object.assign(new Error("Click again"), { code: "PERMISSION_DENIED" }))
          : Promise.resolve({ actionId: "accepted" }),
    });
    await app.load({ experiments: { e1: PLANNED } });
    button("Go: approve this plan").click();
    await waitFor(() => expect(document.body.textContent).toContain("Retry"));
    expect(app.writes).toEqual([]);
    fill("fb-plan", "Change the plan before approving");
    expect(button("Retry").disabled).toBe(true);
    button("Retry").disabled = false;
    button("Retry").click();
    await new Promise((resolve) => {
      setTimeout(resolve, 25);
    });
    expect(app.requests).toHaveLength(1);
    expect(app.writes).toEqual([]);
    fill("fb-plan", "");
    await waitFor(() => expect(button("Retry").disabled).toBe(false));
    button("Retry").click();
    await waitFor(() => expect(app.requests).toHaveLength(2));
    await waitFor(() =>
      expect(app.watches.some((watch) => watch.options?.actionIds?.includes("accepted"))).toBe(
        true,
      ),
    );
    expect(app.writes).toEqual([]);
    expect(app.requests).toHaveLength(2);
    expect(app.requests[0].params.request_id).toBe(app.requests[1].params.request_id);
  });

  it("does not repeat Go when only saving its feedback fails", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    app.failing.experiments = 1;
    button("Go: approve this plan").click();
    await waitFor(() => expect(document.body.textContent).toContain("saving the note failed"));
    button("Retry").click();
    await waitFor(() => expect(app.writes).toHaveLength(1));
    expect(app.requests).toHaveLength(1);
  });

  it("revises with exact bindings and does not enable a draft auto-stop", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    fill("fb-plan", "Choose stop_automatically for this experiment.");
    button("Revise plan with feedback").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0]).toMatchObject({
      action: "revise_plan",
      writesBefore: 0,
      params: {
        experiment_id: "e1",
        plan_revision: 1,
        feedback: "Choose stop_automatically for this experiment.",
      },
    });
    expect(document.querySelector("[data-safety='draft']")?.textContent).toContain("Ask me first");
  });

  it("uses approved safety settings, never an unapproved running draft", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: { ...RUNNING, plan: { ...PLAN, revision: 2, guardrail_action: "stop_automatically" } },
      },
    });
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "Ask me first",
    );
    expect(document.querySelector("[data-safety='approved']")?.textContent).not.toContain(
      "at once",
    );
    expect(app.requests).toEqual([]);
  });

  it("shows a current Go-approved automatic stop prominently", async () => {
    const automatic = { ...PLAN, guardrail_action: "stop_automatically" };
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, plan: automatic, approved_plan: automatic } },
    });
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "Stop on its own",
    );
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "serve control to the whole approved population immediately",
    );
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "Every other flag change still needs an approved task",
    );
  });

  it("disables automatic stop display while an edited plan waits for Go", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...PLANNED,
          plan: { ...PLAN, revision: 2 },
          approved_plan: { ...PLAN, guardrail_action: "stop_automatically" },
        },
      },
    });
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "automatic stop not active",
    );
    expect(document.body.textContent).toContain("Plan revision pending");
    expect(
      Array.from(document.querySelectorAll("button")).some(
        (node) => node.textContent === "Pick a different target",
      ),
    ).toBe(false);
  });

  it("routes a task answer with question and unique answer identity before saving it", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: RUNNING }, tasks: { t1: TASK } });
    button("Approve").click();
    await waitFor(() => expect(app.writes).toHaveLength(1));
    const question = JSON.stringify([
      TASK.status,
      TASK.title,
      TASK.kind,
      TASK.ask,
      "",
      [],
      TASK.asked_at,
    ]);
    const digest = createHash("sha256").update(question).digest("hex");
    expect(app.requests[0]).toMatchObject({
      action: "respond_to_task",
      writesBefore: 0,
      params: {
        task_id: "t1",
        decision: "approve",
        asked_at: TASK.asked_at,
        question: digest,
        answer_id: expect.any(String),
      },
    });
    expect(app.writes[0]).toMatchObject({
      collection: "tasks",
      value: { response: { decision: "approve", answer_id: app.requests[0].params.answer_id } },
    });
  });

  it.each(["option", "free text"])("keeps blocked questions answerable with %s", async (mode) => {
    const app = startTester();
    await app.load({
      experiments: { e1: RUNNING },
      tasks: {
        t1: {
          ...TASK,
          status: "blocked",
          title: "Metric access missing",
          options: ["Wait", "Stop"],
        },
      },
    });
    expect(document.querySelector("[aria-label='Waiting on you']")?.textContent).toContain(
      "Metric access missing",
    );
    const answer = mode === "option" ? "Wait" : "Wait for a verified metrics source";
    if (mode === "option") button("Wait").click();
    else {
      fill("resp-t1", answer);
      button("Send answer").click();
    }
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).toMatchObject({ decision: "answer", text: answer });
  });

  it.each(["Pause", "Resume"])("requests %s without a page flag write", async (label) => {
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, stage: label === "Resume" ? "paused" : "running" } },
    });
    button(label).click();
    if (label === "Pause") {
      await waitFor(() => expect(document.body.textContent).toContain("Pause monitoring?"));
      expect(document.body.textContent).toContain(
        "The flag stays where it is, guardrails are not checked, and automatic stop is suspended",
      );
      expect(app.requests).toEqual([]);
      button("Pause monitoring").click();
    }
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0]).toMatchObject({
      action: "control_experiment",
      params: { experiment_id: "e1", command: label.toLowerCase() },
    });
    expect(app.writes).toEqual([]);
  });

  it("requires Stop confirmation and disables its confirmation during a request", async () => {
    let accept!: (receipt: { actionId: string }) => void;
    const app = startTester({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    await app.load({ experiments: { e1: { ...RUNNING, stage: "paused" } } });
    button("Stop").click();
    await waitFor(() => expect(document.body.textContent).toContain("The flag is NOT turned off"));
    button("Resume").click();
    await waitFor(() => expect(button("Stop").disabled).toBe(true));
    expect(app.requests).toHaveLength(1);
    button("Stop").click();
    expect(app.requests).toHaveLength(1);
    accept({ actionId: "paused" });
  });

  it("shows copied state without treating source approval as automatic-stop authority", async () => {
    const automatic = { ...PLAN, guardrail_action: "stop_automatically" };
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          plan: automatic,
          approved_plan: automatic,
          owner_space_id: "source-space",
        },
      },
    });
    expect(document.body.textContent).toContain("Copied A/B test");
    expect(document.querySelector("[data-safety='approved']")?.textContent).toContain(
      "Ask me first",
    );
    button("Resume").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).toMatchObject({ command: "resume" });
  });

  it("renders bounded per-variant lines, thresholds, tables and a readout", async () => {
    const app = startTester();
    const percentages = [1, 2, 5, 10, 20, 30, 40, 50];
    const plan = {
      ...PLAN,
      duration_days: 120,
      ramp: percentages.map((percentage) => ({
        percentage,
        min_hours: 24,
        min_sample_per_variant: 10000,
      })),
    };
    const points = Array.from(
      { length: AB_TESTER_SERIES_SCHEMA.properties.points.maxItems },
      (_, index) => ({
        ...SERIES.points[0],
        at: new Date(Date.UTC(2026, 0, 1) + index * 86400000).toISOString(),
        step: Math.floor(index / 15),
        label: "Check " + (index + 1),
      }),
    );
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: "paused",
          plan,
          approved_plan: plan,
          current_step: 7,
          readout: {
            effect: 1.2,
            lower: 0.2,
            upper: 2.2,
            confidence: "95% interval",
            summary: "A synthetic positive effect.",
            guardrails: "Error rate remained below threshold.",
            recommendation: "ship",
          },
        },
      },
      series: { errors: { ...SERIES, points } },
      steps: Object.fromEntries(
        percentages.map((percentage, step) => [
          "s" + step,
          {
            experiment_id: "e1",
            step,
            percentage,
            status: "complete",
            control_n: 12000,
            treatment_n: 11000,
          },
        ]),
      ),
    });
    expect(document.querySelectorAll("[data-chart]")).toHaveLength(2);
    expect(document.body.textContent).toContain("Threshold");
    expect(document.querySelectorAll("[data-chart] circle")).toHaveLength(240);
    expect(document.querySelectorAll('[data-omnigent-ref^="steps/"]')).toHaveLength(8);
    expect(document.body.textContent).toContain("Step 8 · 50% · complete");
    expect(document.body.textContent).toContain("Readout · ship");
    expect(document.body.textContent).toContain("not permission to ship or kill");
    const tables = Array.from(document.querySelectorAll<HTMLButtonElement>("button")).filter(
      (node) => node.textContent === "Table",
    );
    tables[0].click();
    await waitFor(() => expect(document.querySelector("table.data")).not.toBeNull());
    expect(document.querySelectorAll("table.data tbody tr")).toHaveLength(120);
    expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
  });

  it("keeps constant-valued guardrails finite", async () => {
    const app = startTester();
    await app.load({
      experiments: { e1: RUNNING },
      series: {
        errors: {
          ...SERIES,
          threshold: 0,
          points: [{ ...SERIES.points[0], control: 0, treatment: 0 }],
        },
      },
    });
    expect(document.querySelectorAll("[data-chart] svg")).toHaveLength(2);
    for (const chart of document.querySelectorAll("[data-chart] svg"))
      expect(chart.outerHTML).not.toMatch(/NaN|Infinity/);
  });

  it("never retries a stale Go against a revised plan", async () => {
    const app = startTester({
      request: () =>
        Promise.reject(Object.assign(new Error("Click again"), { code: "PERMISSION_DENIED" })),
    });
    await app.load({ experiments: { e1: PLANNED } });
    button("Go: approve this plan").click();
    await waitFor(() => expect(document.body.textContent).toContain("Retry"));
    await app.update("experiments", "e1", { ...PLANNED, plan: { ...PLAN, revision: 2 } });
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    expect(
      Array.from(document.querySelectorAll("button")).some((node) => node.textContent === "Retry"),
    ).toBe(false);
    expect(app.requests).toHaveLength(1);
    button("Go: approve this plan").click();
    await waitFor(() => expect(app.requests).toHaveLength(2));
    expect(app.requests[1].params.plan_revision).toBe(2);
  });

  it("rejects an oversized UTF-8 action before requesting or saving it", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    fill("fb-plan", "界".repeat(3000));
    button("Revise plan with feedback").click();
    await waitFor(() => expect(document.body.textContent).toContain("too long to send"));
    expect(app.requests).toEqual([]);
    expect(app.writes).toEqual([]);
  });

  it("keeps an uncertain control interlocked and retries its original operation", async () => {
    let calls = 0;
    const app = startTester({
      request: () =>
        ++calls === 1
          ? Promise.reject(
              Object.assign(new Error("Receipt lost"), { operationId: "control-original" }),
            )
          : Promise.resolve({ actionId: "recovered" }),
    });
    await app.load({ experiments: { e1: RUNNING } });
    button("Pause").click();
    await waitFor(() => expect(document.body.textContent).toContain("Pause monitoring?"));
    button("Pause monitoring").click();
    await waitFor(() => expect(document.body.textContent).toContain("may have been accepted"));
    await app.update("tasks", "t1", TASK);
    await waitFor(() => expect(button("Pause").disabled).toBe(true));
    expect(button("Stop").disabled).toBe(true);
    button("Retry").click();
    await waitFor(() => expect(app.requests).toHaveLength(2));
    expect(app.requests[1].options).toEqual({ idempotencyKey: "control-original" });
    expect(app.requests[1].params).toEqual(app.requests[0].params);
  });

  it("does not replace an answer that won while its request was in flight", async () => {
    let accept!: (receipt: { actionId: string }) => void;
    const app = startTester({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    await app.load({ experiments: { e1: RUNNING }, tasks: { t1: TASK } });
    button("Approve").click();
    await app.update("tasks", "t1", {
      ...TASK,
      response: { decision: "reject", text: "Keep control", answer_id: "first-answer" },
    });
    app.writes.splice(0);
    accept({ actionId: "late-answer" });
    await waitFor(() =>
      expect(document.body.textContent).toContain("Someone already answered this"),
    );
    expect(app.writes).toEqual([]);
  });

  it("preserves a breach shutdown while refusing plan feedback", async () => {
    const offTask = {
      ...TASK,
      kind: "guardrail_stop",
      flag_key: PLAN.flag.key,
      population: PLAN.flag.targeting,
      owner_session_id: "owner",
      from_percentage: 25,
      to_percentage: 0,
    };
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, stage: "paused", guardrail_status: "awaiting_approval" } },
      tasks: { t1: offTask },
    });
    expect(button("Revise plan with feedback").disabled).toBe(true);
    expect(document.body.textContent).toContain(
      "resolve the guardrail breach before changing the plan",
    );
    fill("fb-running", "Switch to stop on its own");
    button("Revise plan with feedback").click();
    expect(app.requests).toEqual([]);
    button("Approve").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).toMatchObject({
      task_id: "t1",
      decision: "approve",
      flag_key: offTask.flag_key,
      population: offTask.population,
      owner_session_id: "owner",
      from_percentage: 25,
      to_percentage: 0,
    });
    expect(action("revise_plan").description).toContain(
      "Preserve guardrail_stop and kill-to-zero/control tasks unchanged",
    );
    expect(AB_TESTER_GUIDE).toContain(
      "Do NOT require a matching plan revision or a running stage for a shutdown",
    );
  });

  it.each(["planned", "done"])("honors an existing shutdown task while %s", async (stage) => {
    const offTask = {
      ...TASK,
      kind: "kill",
      flag_key: PLAN.flag.key,
      population: PLAN.flag.targeting,
      owner_session_id: "owner",
      from_percentage: 25,
      to_percentage: 0,
    };
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, stage, plan: { ...PLAN, revision: 2 } } },
      tasks: { t1: offTask },
    });
    button("Approve").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).toMatchObject({
      task_id: "t1",
      plan_revision: 1,
      to_percentage: 0,
      population: PLAN.flag.targeting,
    });
    expect(action("respond_to_task").description).toContain(
      "bypass stage and plan revision checks in ANY stage",
    );
    expect(AB_TESTER_GUIDE).toContain(
      "Preserve guardrail_stop and kill-to-control approvals across revisions and Stop",
    );
  });

  it("blocks Go until feedback is revised or cleared", async () => {
    const automatic = { ...PLAN, guardrail_action: "stop_automatically" };
    const app = startTester({
      request: () =>
        Promise.reject(Object.assign(new Error("Click again"), { code: "PERMISSION_DENIED" })),
    });
    await app.load({ experiments: { e1: { ...PLANNED, plan: automatic } } });
    fill("fb-plan", "Use ask me first instead");
    await waitFor(() => expect(button("Go: approve this plan").disabled).toBe(true));
    expect(document.body.textContent).toContain(
      "Send this with Revise, or clear it to approve this revision",
    );
    button("Go: approve this plan").click();
    expect(app.requests).toEqual([]);
    fill("fb-plan", "");
    await waitFor(() => expect(button("Go: approve this plan").disabled).toBe(false));
    button("Go: approve this plan").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).not.toHaveProperty("note");
    await waitFor(() => expect(document.body.textContent).toContain("Retry"));
    fill("fb-plan", "Use ask me first instead");
    expect(button("Retry").disabled).toBe(true);
    button("Retry").disabled = false;
    button("Retry").click();
    await new Promise((resolve) => {
      setTimeout(resolve, 25);
    });
    expect(app.requests).toHaveLength(1);
    expect(app.writes).toEqual([]);
    expect(action("start_experiment").description).toContain(
      "If params.note asks for ANY plan change, refuse without starting",
    );
    expect(AB_TESTER_GUIDE).toContain("Never ignore a note contradicting the displayed plan");
  });

  it("uses plain-language safety settings and a daily cadence", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    const card = document.querySelector("[data-safety='draft']")!;
    expect(card.textContent).toContain("Ask me first (default)");
    expect(card.textContent).not.toMatch(/guardrail_action|ask_first|stop_automatically/);
    expect(document.body.textContent).toContain("Every day");
    expect((document.getElementById("fb-plan") as HTMLTextAreaElement).placeholder).not.toMatch(
      /guardrail_action|stop_automatically/,
    );
  });

  it("keeps exposure and charts visible while a running plan revision waits", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: "planned",
          plan: { ...PLAN, revision: 2 },
          flag_state: { percentage: 25 },
          guardrail_status: "ok",
        },
      },
      series: { errors: SERIES },
    });
    expect(document.body.textContent).toContain("Running state");
    expect(document.body.textContent).toContain("25%");
    expect(document.body.textContent).toContain(
      "Guardrails are not being checked and automatic stop is off until Go",
    );
    expect(document.querySelectorAll("[data-chart]")).toHaveLength(2);
  });

  it.each(["running", "paused", "planned", "done"])(
    "confirms a live-bound turn-off while %s",
    async (stage) => {
      const app = startTester();
      await app.load({
        experiments: {
          e1: {
            ...RUNNING,
            stage,
            flag_state: {
              flag_key: PLAN.flag.key,
              population: PLAN.flag.targeting,
              percentage: 25,
            },
          },
        },
      });
      button("Turn the flag off").click();
      await waitFor(() =>
        expect(document.body.textContent).toContain("This approves serving control only"),
      );
      expect(app.requests).toEqual([]);
      button("Turn off").click();
      await waitFor(() => expect(app.requests).toHaveLength(1));
      expect(app.requests[0]).toMatchObject({
        action: "turn_flag_off",
        params: {
          experiment_id: "e1",
          owner_session_id: "owner",
          flag_key: PLAN.flag.key,
          population: PLAN.flag.targeting,
          from_percentage: 25,
          to_percentage: 0,
          approval_id: expect.any(String),
        },
      });
      expect(app.requests[0].params).not.toHaveProperty("plan_revision");
      expect(action("turn_flag_off").description).toContain(
        "derive the canonical key/population ONLY from approved_plan.flag",
      );
    },
  );

  it("makes Check now reachable and evaluation refuse active experiments", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: RUNNING } });
    button("Check now").click();
    await waitFor(() => expect(app.requests[0]?.action).toBe("check_experiment"));
    expect(action("evaluate_experiment").description).toContain(
      "Refuse if running, paused or approved_plan exists",
    );
    expect(AB_TESTER_GUIDE).toContain("space session, which cancels its OWN timers");
  });

  it("does not show a zero-step denominator when a copy clears approval", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...PLANNED,
          stage: "paused",
          owner_session_id: "owner",
          owner_space_id: "app1",
          current_step: 2,
        },
      },
    });
    expect(document.body.textContent).toContain("3 of 4");
    expect(document.body.textContent).not.toContain("3 of 0");
  });

  it("keeps declared-field plain-ASCII schema sizing inside its real reserve", () => {
    const properties = AB_TESTER_EXPERIMENT_SCHEMA.properties;
    expect(jsonBytes(schemaAsciiMaximum(AB_TESTER_PLAN_SCHEMA))).toBeLessThanOrEqual(
      AB_TESTER_PLAN_BUDGET,
    );
    for (const [key, reserve] of Object.entries(AB_TESTER_RECORD_RESERVES)) {
      const maximum =
        key === "metadata"
          ? schemaAsciiMaximum({
              type: "object",
              properties: Object.fromEntries(
                Object.entries(properties).filter(
                  ([field]) =>
                    !["plan", "approved_plan"].includes(field) &&
                    !(field in AB_TESTER_RECORD_RESERVES),
                ),
              ),
            })
          : schemaAsciiMaximum(properties[key as keyof typeof properties]);
      expect(jsonBytes(maximum), key).toBeLessThanOrEqual(reserve);
    }
  });

  it.each([
    ["escaped ASCII", '"'],
    ["multi-byte", String.fromCodePoint(0x10000)],
  ])("fits every real record reserve with %s text", (_label, glyph) => {
    const fillReserve = (value: Record<string, unknown>, target: number, schema: unknown) => {
      const width = jsonBytes(glyph) - 2;
      for (const [holder, key, cap] of schemaStringSlots(value, schema)) {
        if (jsonBytes(value) >= target) break;
        holder[key] = "";
        const room = Math.min(target - jsonBytes(value), cap * width);
        holder[key] = glyph.repeat(Math.floor(room / width)) + "x".repeat(room % width);
      }
      expect(jsonBytes(value)).toBe(target);
    };
    const properties = AB_TESTER_EXPERIMENT_SCHEMA.properties;
    const maximalPlan = schemaAsciiMaximum(AB_TESTER_PLAN_SCHEMA) as Record<string, unknown>;
    fillReserve(maximalPlan, AB_TESTER_PLAN_BUDGET, AB_TESTER_PLAN_SCHEMA);
    const metadataSchema = {
      type: "object",
      properties: Object.fromEntries(
        Object.entries(properties).filter(
          ([key]) =>
            !["plan", "approved_plan"].includes(key) && !(key in AB_TESTER_RECORD_RESERVES),
        ),
      ),
    };
    const metadata = schemaAsciiMaximum(metadataSchema) as Record<string, unknown>;
    fillReserve(metadata, AB_TESTER_RECORD_RESERVES.metadata, metadataSchema);
    const record = { ...metadata, plan: maximalPlan, approved_plan: maximalPlan } as Record<
      string,
      unknown
    >;
    for (const [key, reserve] of Object.entries(AB_TESTER_RECORD_RESERVES)) {
      if (key === "metadata") continue;
      const fieldSchema = properties[key as keyof typeof properties];
      const wrapperSchema = { type: "object", properties: { value: fieldSchema } };
      const wrapper = { value: schemaAsciiMaximum(fieldSchema) };
      fillReserve(wrapper, reserve + jsonBytes({ value: null }) - 4, wrapperSchema);
      record[key] = wrapper.value;
      expect(jsonBytes(record[key])).toBe(reserve);
    }
    const budgetIssue = new Function(
      "jsonBytes",
      "PLAN_BUDGET",
      "RECORD_BUDGET",
      "RECORD_RESERVES",
      AB_TESTER_RECORD_BUDGET_HELPERS + ";return recordBudgetIssue;",
    )(jsonBytes, AB_TESTER_PLAN_BUDGET, AB_TESTER_RECORD_BUDGET, AB_TESTER_RECORD_RESERVES) as (
      record: Record<string, unknown>,
    ) => string;
    expect(budgetIssue(record)).toBe("");
    const actualKitBudget = new Function(
      SPACE_INTERACTION_HELPERS + ";return RECORD_BUDGET;",
    )() as number;
    expect(AB_TESTER_RECORD_BUDGET).toBe(actualKitBudget);
    expect(jsonBytes(record)).toBeLessThanOrEqual(actualKitBudget);
    expect(AB_TESTER_HTML).toContain("const PLAN_BUDGET = " + AB_TESTER_PLAN_BUDGET);
    expect(AB_TESTER_HTML).toContain(JSON.stringify(AB_TESTER_RECORD_RESERVES));
  });

  it("refuses to approve a plan over the per-plan byte budget", async () => {
    const huge = {
      ...PLAN,
      summary: String.fromCodePoint(0x10000).repeat(300),
      hypothesis: String.fromCodePoint(0x10000).repeat(400),
      decision_rule: String.fromCodePoint(0x10000).repeat(500),
      markdown: String.fromCodePoint(0x10000).repeat(200),
      flag: { ...PLAN.flag, code: String.fromCodePoint(0x10000).repeat(300) },
      success_metric: {
        ...PLAN.success_metric,
        how_measured: String.fromCodePoint(0x10000).repeat(500),
      },
    };
    const app = startTester();
    await app.load({ experiments: { e1: { ...PLANNED, plan: huge } } });
    button("Go: approve this plan").click();
    await waitFor(() => expect(document.body.textContent).toContain("7 KiB plan budget"));
    expect(app.requests).toEqual([]);
    expect(app.writes).toEqual([]);
  });

  it("refuses a drifted observed flag instead of authorizing an unrelated flag", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          flag_state: { flag_key: "another_flag", population: PLAN.flag.targeting, percentage: 25 },
        },
      },
    });
    expect(button("Turn the flag off").disabled).toBe(true);
    expect(document.body.textContent).toContain(
      "observed flag or population differs from the experiment's approved scope",
    );
    button("Turn the flag off").click();
    expect(app.requests).toEqual([]);
    expect(document.body.textContent).toContain("Approved flag: " + PLAN.flag.key);
  });

  it("refuses forged shutdown scope and uses the approved plan ahead of an edited draft", () => {
    const scopeIssue = new Function(
      AB_TESTER_SHUTDOWN_SCOPE_HELPERS + ";return shutdownScopeIssue;",
    )() as (value: unknown, requested: unknown, observed?: unknown) => string;
    const experiment = { ...RUNNING, plan: { ...PLAN, flag: { ...PLAN.flag, key: "draft_flag" } } };
    expect(
      scopeIssue(experiment, { flag_key: "another_flag", population: PLAN.flag.targeting }),
    ).toContain("Refused");
    expect(
      scopeIssue(experiment, {
        flag_key: PLAN.flag.key,
        population: "Everyone, outside the experiment",
      }),
    ).toContain("Refused");
    expect(
      scopeIssue(experiment, { flag_key: "draft_flag", population: PLAN.flag.targeting }),
    ).toContain("Refused");
    expect(
      scopeIssue({ ...PLANNED }, { flag_key: PLAN.flag.key, population: PLAN.flag.targeting }),
    ).toBe("");
    expect(action("turn_flag_off").description).toContain(
      "Refuse and ask if params or live scope differ",
    );
    expect(action("respond_to_task").description).toContain(
      "On scope mismatch refuse and follow the guide’s resolve_scope input path",
    );
    expect(AB_TESTER_GUIDE).toContain("NEVER flag_state");
  });

  it("turns off after an intervening ramp without treating old exposure as a precondition", async () => {
    let accept!: (receipt: { actionId: string }) => void;
    const app = startTester({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    const flag_state = {
      flag_key: PLAN.flag.key,
      population: PLAN.flag.targeting,
      percentage: 5,
      observed_at: "2026-11-30T10:00:00Z",
    };
    await app.load({ experiments: { e1: { ...RUNNING, flag_state } }, tasks: { t1: TASK } });
    button("Turn the flag off").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This approves serving control only"),
    );
    expect(document.body.textContent).toContain("Approved population: " + PLAN.flag.targeting);
    expect(document.body.textContent).toContain("Observed population: " + PLAN.flag.targeting);
    expect(document.body.textContent).not.toContain("at an unknown time");
    button("Turn off").click();
    await waitFor(() =>
      expect((document.getElementById("approve-t1") as HTMLButtonElement).disabled).toBe(true),
    );
    await app.update("experiments", "e1", {
      ...RUNNING,
      flag_state: { ...flag_state, percentage: 25 },
    });
    const issue = new Function(
      AB_TESTER_SHUTDOWN_SCOPE_HELPERS + ";return shutdownScopeIssue;",
    )() as (value: unknown, params: unknown, observed: unknown) => string;
    expect(issue(RUNNING, app.requests[0].params, { ...flag_state, percentage: 25 })).toBe("");
    expect(app.requests[0].params.from_percentage).toBe(5);
    expect(action("turn_flag_off").description).toContain(
      "higher live exposure MUST still be turned off",
    );
    expect(action("turn_flag_off").description).toContain("Supersede outstanding ramp approvals");
    expect(action("turn_flag_off").description).toContain("running becomes paused");
    accept({ actionId: "a1" });
  });

  it("shows a refused shutdown result instead of implying control was served", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: { ...RUNNING, flag_state: { percentage: 25 } } } });
    button("Turn the flag off").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This approves serving control only"),
    );
    button("Turn off").click();
    await waitFor(() => expect(app.watches.length).toBeGreaterThan(1));
    app.watches[0].listener({
      status: "live",
      items: [
        {
          id: "a1",
          action: "turn_flag_off",
          status: "done",
          summary: "Refused: scope mismatch; the flag was not changed.",
        },
      ],
    });
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Refused: scope mismatch; the flag was not changed",
      ),
    );
    expect(document.body.textContent).toContain(
      "A finished request does not confirm control was served",
    );
  });

  it("disables a copied space's turn-off until adoption", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: { ...RUNNING, owner_space_id: "source-space", flag_state: { percentage: 25 } },
      },
    });
    expect(button("Turn the flag off").disabled).toBe(true);
    expect(document.body.textContent).toContain("This copy has not been adopted");
  });

  it("blocks plan controls while a shutdown request is in flight", async () => {
    let accept!: (receipt: { actionId: string }) => void;
    const app = startTester({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: "planned",
          plan: { ...PLAN, revision: 2 },
          flag_state: { percentage: 25 },
        },
      },
    });
    button("Turn the flag off").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This approves serving control only"),
    );
    button("Turn off").click();
    await waitFor(() => expect(button("Go: approve this plan").disabled).toBe(true));
    expect(button("Revise plan with feedback").disabled).toBe(true);
    accept({ actionId: "a1" });
  });

  it("offers read-only breach recovery after rejecting a stop", async () => {
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, stage: "paused", guardrail_status: "awaiting_approval" } },
      tasks: {
        t1: {
          ...TASK,
          kind: "guardrail_stop",
          status: "skipped",
          response: { decision: "reject", answer_id: "rejected" },
        },
      },
    });
    button("Check now").click();
    await waitFor(() => expect(app.requests[0]?.action).toBe("check_experiment"));
    expect(action("check_experiment").description).toContain("READ-ONLY guardrail recheck");
    expect(action("check_experiment").description).toContain(
      "Fresh passing guardrails clear a rejected/dismissed breach to ok, leave paused",
    );
    expect(AB_TESTER_GUIDE).toContain(
      "Rejecting a guardrail_stop only skips that task, not this recovery path",
    );
  });

  it("keeps the focused feedback textarea node during IME input", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: PLANNED } });
    const field = document.getElementById("fb-plan") as HTMLTextAreaElement;
    field.focus();
    field.dispatchEvent(new Event("compositionstart", { bubbles: true }));
    fill("fb-plan", "変更");
    await app.update("experiments", "e1", {
      ...PLANNED,
      title: "Snapshot received during composition",
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 35);
    });
    expect(document.getElementById("fb-plan")).toBe(field);
    expect(document.activeElement).toBe(field);
    expect(button("Go: approve this plan").disabled).toBe(true);
    field.dispatchEvent(new Event("compositionend", { bubbles: true }));
    await waitFor(() =>
      expect(document.body.textContent).toContain("Snapshot received during composition"),
    );
  });

  it("does not require an observed percentage before approving control delivery", async () => {
    const app = startTester();
    await app.load({ experiments: { e1: RUNNING } });
    expect(button("Turn the flag off").disabled).toBe(false);
    button("Turn the flag off").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This approves serving control only"),
    );
    button("Turn off").click();
    await waitFor(() => expect(app.requests[0]?.action).toBe("turn_flag_off"));
    expect(app.requests[0].params.flag_key).toBe(PLAN.flag.key);
    expect(action("turn_flag_off").params?.required).not.toContain("from_percentage");
  });

  it("refuses an unrelated shutdown task before requesting or saving approval", async () => {
    const app = startTester();
    await app.load({
      experiments: { e1: RUNNING },
      tasks: {
        t1: {
          ...TASK,
          kind: "guardrail_stop",
          to_percentage: 0,
          flag_key: "another_flag",
          population: PLAN.flag.targeting,
        },
      },
    });
    button("Approve").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "requested flag or population differs from the experiment's approved scope",
      ),
    );
    expect(app.requests).toEqual([]);
    expect(app.writes).toEqual([]);
  });

  it("does not let copied shutdown responses deadlock adoption", async () => {
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, owner_space_id: "source-space" } },
      tasks: {
        t1: {
          ...TASK,
          kind: "guardrail_stop",
          to_percentage: 0,
          response: { decision: "approve", answer_id: "source-approval" },
        },
      },
    });
    expect(button("Resume").disabled).toBe(false);
    expect(button("Turn the flag off").disabled).toBe(true);
  });

  it("approves a minimal agent-written guardrail_stop with canonical defaults", async () => {
    const task = {
      experiment_id: "e1",
      title: "Stop after the breach",
      kind: "guardrail_stop",
      status: "needs_approval",
      ask: "Serve control to the whole approved population?",
      detail: "The error-rate guardrail broke.",
      asked_at: "2026-11-30T10:00:00Z",
    };
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: "paused",
          guardrail_status: "awaiting_approval",
          flag_state: { percentage: 25 },
        },
      },
      tasks: { t1: task },
    });
    button("Approve").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0]).toMatchObject({
      action: "respond_to_task",
      params: {
        task_id: "t1",
        decision: "approve",
        flag_key: PLAN.flag.key,
        population: PLAN.flag.targeting,
        owner_session_id: "owner",
        from_percentage: 25,
        to_percentage: 0,
      },
    });
    expect(AB_TESTER_GUIDE).toContain("Every shutdown task must store these fields");
    expect(action("respond_to_task").description).toContain(
      "fill missing binding fields from the canonical plan; refuse explicit mismatches",
    );
  });

  it("offers a read-only scope-resolution question after observed drift", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          flag_state: {
            flag_key: PLAN.flag.key,
            population: "Different live targeting",
            percentage: 25,
          },
        },
      },
    });
    button("Review live targeting").click();
    await waitFor(() => expect(app.requests[0]?.action).toBe("resolve_scope"));
    expect(action("resolve_scope").description).toContain("Never change the flag");
    expect(action("resolve_scope").description).toContain("Raise one needs_input task");
    expect(action("resolve_scope").description).toContain(
      "Require Go for that corrected plan and a new shutdown approval",
    );
  });

  it("retains adopted shutdown scope when a later draft targets another flag", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: "paused",
          approved_at: undefined,
          plan: {
            ...PLAN,
            revision: 2,
            flag: { ...PLAN.flag, key: "draft_flag", targeting: "Draft population" },
          },
        },
      },
    });
    button("Turn the flag off").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This approves serving control only"),
    );
    button("Turn off").click();
    await waitFor(() => expect(app.requests).toHaveLength(1));
    expect(app.requests[0].params).toMatchObject({
      flag_key: PLAN.flag.key,
      population: PLAN.flag.targeting,
    });
    expect(AB_TESTER_GUIDE).toContain("Retain approved_plan for shutdown scope");
    expect(action("control_experiment").description).toContain(
      "if approved_at is missing return to planned",
    );
  });

  it.each(
    ["ship", "deploy", "other"].flatMap((kind) => [
      [kind, "request"],
      [kind, "unanswered breach"],
    ]),
  )("blocks %s exposure increases while shutdown is pending (%s)", async (kind, mode) => {
    let accept!: (receipt: { actionId: string }) => void;
    const app = startTester({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    const breach = mode === "unanswered breach";
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: breach ? "paused" : "running",
          guardrail_status: breach ? "awaiting_approval" : "ok",
          flag_state: { percentage: 25 },
        },
      },
      tasks: {
        t1: { ...TASK, kind, from_percentage: 25, to_percentage: 100 },
        ...(breach
          ? {
              stop: {
                ...TASK,
                title: "Stop for the breach",
                kind: "guardrail_stop",
                to_percentage: 0,
              },
            }
          : {}),
      },
    });
    if (!breach) {
      button("Turn the flag off").click();
      await waitFor(() =>
        expect(document.body.textContent).toContain("This approves serving control only"),
      );
      button("Turn off").click();
    } else {
      expect(button("Turn the flag off").disabled).toBe(false);
      expect((document.getElementById("approve-stop") as HTMLButtonElement).disabled).toBe(false);
    }
    await waitFor(() =>
      expect((document.getElementById("approve-t1") as HTMLButtonElement).disabled).toBe(true),
    );
    const count = app.requests.length;
    (document.getElementById("approve-t1") as HTMLButtonElement).click();
    expect(app.requests).toHaveLength(count);
    if (!breach) accept({ actionId: "a1" });
  });

  it("fits a suggested multi-byte description instead of refusing the pick", async () => {
    const description = String.fromCodePoint(0x10000).repeat(1500);
    const app = startTester();
    await app.load({
      suggestions: { s1: { title: "Synthetic suggestion", status: "open", description } },
    });
    button("Test this").click();
    await waitFor(() => expect(app.requests[0]?.action).toBe("evaluate_experiment"));
    const value = app.writes.find((w) => w.collection === "experiments")!.value as {
      description: string;
    };
    expect(value.description.length).toBeGreaterThan(0);
    expect(description.startsWith(value.description)).toBe(true);
    expect(jsonBytes(value.description)).toBeLessThanOrEqual(AB_TESTER_RECORD_RESERVES.description);
  });

  it.each(["blocked", "needs_approval"])(
    "does not lock controls for a refused kill stored as %s with an old approve",
    async (status) => {
      const app = startTester();
      await app.load({
        experiments: { e1: { ...RUNNING, flag_state: { percentage: 25 } } },
        tasks: {
          refused: {
            ...TASK,
            kind: "kill",
            status,
            to_percentage: 0,
            response: { decision: "approve", answer_id: "earlier-answer" },
            result: "Refused: scope drift. Review live targeting.",
          },
        },
      });
      for (const label of ["Pause", "Stop", "Turn the flag off", "Revise plan with feedback"])
        expect(button(label).disabled, label).toBe(false);
      for (const name of ["respond_to_task", "turn_flag_off"])
        expect(action(name).description).toContain(
          "never leave needs_approval with an approve response",
        );
      expect(AB_TESTER_GUIDE).toContain(
        "blocked with reason/next step (resolve_scope), or skipped",
      );
      expect(AB_TESTER_GUIDE).toContain("Ramp and ship execution require nonempty approved_at");
      expect(action("respond_to_task").description).toContain(
        "Ramp and ship execution require nonempty approved_at",
      );
    },
  );

  it("locks a running shutdown task without depending on a saved approve", async () => {
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, flag_state: { percentage: 25 } } },
      tasks: { shutdown: { ...TASK, kind: "kill", status: "running", to_percentage: 0 } },
    });
    expect(button("Turn the flag off").disabled).toBe(true);
    await app.update("tasks", "shutdown", {
      ...TASK,
      kind: "kill",
      status: "blocked",
      to_percentage: 0,
      result: "Refused; review live targeting.",
    });
    await waitFor(() => expect(button("Turn the flag off").disabled).toBe(false));
  });

  it.each([false, true])(
    "keeps a local shutdown answer interlocked until its action refuses, not forever after approve (receipt-loss Retry: %s)",
    async (retry) => {
      let accept!: (receipt: { actionId: string }) => void;
      let attempts = 0;
      const app = startTester({
        request: () =>
          retry && ++attempts === 1
            ? Promise.reject(
                Object.assign(new Error("Receipt lost"), { operationId: "shutdown-operation" }),
              )
            : new Promise((resolve) => {
                accept = resolve;
              }),
      });
      const shutdown = {
        ...TASK,
        kind: "kill",
        to_percentage: 0,
        flag_key: PLAN.flag.key,
        population: PLAN.flag.targeting,
      };
      await app.load({
        experiments: { e1: { ...RUNNING, flag_state: { percentage: 25 } } },
        tasks: { shutdown, ramp: { ...TASK, title: "Ramp after shutdown" } },
      });
      (document.getElementById("approve-shutdown") as HTMLButtonElement).click();
      await waitFor(() =>
        expect((document.getElementById("approve-ramp") as HTMLButtonElement).disabled).toBe(true),
      );
      if (retry) {
        await waitFor(() => expect(document.body.textContent).toContain("may have been accepted"));
        const saved = await app.collection("tasks").replace("shutdown", {
          ...shutdown,
          response: {
            decision: "approve",
            text: "",
            answer_id: app.requests[0].params.answer_id,
          },
        });
        app.listeners.tasks({
          status: "live",
          items: [saved, (await app.collection("tasks").get("ramp"))!],
        });
        app.writes.splice(0);
        await waitFor(() =>
          expect((document.getElementById("approve-ramp") as HTMLButtonElement).disabled).toBe(
            true,
          ),
        );
        expect(button("Turn the flag off").disabled).toBe(true);
        expect(button("Retry").disabled).toBe(false);
        button("Retry").click();
        await waitFor(() => expect(app.requests).toHaveLength(2));
        expect(app.requests[1].options).toEqual({ idempotencyKey: "shutdown-operation" });
      }
      accept({ actionId: "a1" });
      if (!retry) await waitFor(() => expect(app.writes).toHaveLength(1));
      await waitFor(() =>
        expect(app.watches.some((watch) => watch.options?.actionIds?.includes("a1"))).toBe(true),
      );
      if (retry) expect(app.writes).toEqual([]);
      app.watches[0].listener({
        status: "live",
        items: [{ id: "a1", action: "respond_to_task", params: null, status: "running" }],
      });
      await waitFor(() =>
        expect((document.getElementById("approve-ramp") as HTMLButtonElement).disabled).toBe(true),
      );
      const requestCount = app.requests.length;
      (document.getElementById("approve-ramp") as HTMLButtonElement).click();
      expect(app.requests).toHaveLength(requestCount);
      app.watches[0].listener({
        status: "live",
        items: [
          {
            id: "a1",
            action: "respond_to_task",
            params: null,
            status: "done",
            summary: "Refused: scope drift.",
          },
        ],
      });
      await waitFor(() =>
        expect((document.getElementById("approve-ramp") as HTMLButtonElement).disabled).toBe(false),
      );
      expect(button("Turn the flag off").disabled).toBe(false);
    },
  );

  it("caps cadence at the durable timer boundary", () => {
    expect(AB_TESTER_PLAN_SCHEMA.properties.cadence_hours.maximum).toBe(277);
    expect(AB_TESTER_MAX_CADENCE_HOURS * 3600).toBeLessThanOrEqual(1000000);
    expect((AB_TESTER_MAX_CADENCE_HOURS + 1) * 3600).toBeGreaterThan(1000000);
    expect(AB_TESTER_GUIDE).toContain("Cadence is capped at 277 hours");
    expect(AB_TESTER_GUIDE).toContain("above 1,000,000 seconds");
  });

  it.each([277, 278])("validates cadence %s hours before Go", async (hours) => {
    const app = startTester();
    await app.load({
      experiments: { e1: { ...PLANNED, plan: { ...PLAN, cadence_hours: hours } } },
    });
    button("Go: approve this plan").click();
    if (hours === 277)
      await waitFor(() => expect(app.requests[0]?.action).toBe("start_experiment"));
    else {
      await waitFor(() => expect(document.body.textContent).toContain("between 1 and 277 hours"));
      expect(app.requests).toEqual([]);
      expect(app.writes).toEqual([]);
    }
  });

  it("rejects an unsupported approved cadence before Resume schedules timers", async () => {
    const plan = { ...PLAN, cadence_hours: 278 };
    const app = startTester();
    await app.load({
      experiments: { e1: { ...RUNNING, stage: "paused", plan, approved_plan: plan } },
    });
    button("Resume").click();
    await waitFor(() => expect(document.body.textContent).toContain("between 1 and 277 hours"));
    expect(app.requests).toEqual([]);
  });

  it("explains how to recover from a metadata reserve refusal", async () => {
    const app = startTester();
    await app.load({
      experiments: {
        e1: {
          ...RUNNING,
          stage: "planned",
          title: "界".repeat(160),
          flag_state: {
            flag_key: "界".repeat(100),
            population: "界".repeat(240),
            note: "界".repeat(100),
            variant: "界".repeat(100),
          },
        },
      },
    });
    button("Go: approve this plan").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("shorten the title and observation notes"),
    );
    expect(document.body.textContent).toContain(
      "preserving approved scope and owner IDs, then retry",
    );
    expect(app.requests).toEqual([]);
  });

  it("re-reads a storage conflict and preserves a winning answer plus unrelated fields", async () => {
    let race = true;
    const winner = { decision: "reject", text: "Keep control", answer_id: "storage-winner" };
    const app = startTester({
      versioned: true,
      replaceHook: async (name, id, value, options, replace) => {
        if (name === "tasks" && race) {
          race = false;
          const current = await app.collection("tasks").get(id);
          await replace(
            id,
            {
              ...(current!.value as Record<string, unknown>),
              response: winner,
              result: "Competing result retained",
            },
            { ifVersion: current!.version },
          );
          const experiment = await app.collection("experiments").get("e1");
          await app.collection("experiments").replace(
            "e1",
            {
              ...(experiment!.value as Record<string, unknown>),
              status_note: "Concurrent experiment update",
              description: "Unrelated context retained",
            },
            { ifVersion: experiment!.version },
          );
        }
        return replace(id, value, options);
      },
    });
    await app.load({ experiments: { e1: RUNNING }, tasks: { t1: TASK } });
    button("Approve").click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Someone already answered this"),
    );
    expect(app.conflicts).toEqual([{ collection: "tasks", id: "t1" }]);
    expect((await app.collection("tasks").get("t1"))?.value).toEqual({
      ...TASK,
      response: winner,
      result: "Competing result retained",
    });
    expect((await app.collection("experiments").get("e1"))?.value).toEqual({
      ...RUNNING,
      status_note: "Concurrent experiment update",
      description: "Unrelated context retained",
    });
  });

  it("retries experiment feedback on storage conflict without losing concurrent fields", async () => {
    let race = true;
    const app = startTester({
      versioned: true,
      replaceHook: async (name, id, value, options, replace) => {
        if (name === "experiments" && race) {
          race = false;
          const current = await app.collection(name).get(id);
          await replace(
            id,
            {
              ...(current!.value as Record<string, unknown>),
              status_note: "Concurrent status retained",
              description: "Concurrent description retained",
            },
            { ifVersion: current!.version },
          );
        }
        return replace(id, value, options);
      },
    });
    await app.load({ experiments: { e1: PLANNED } });
    button("Go: approve this plan").click();
    await waitFor(() => expect(app.writes).toHaveLength(2));
    expect(app.conflicts).toEqual([{ collection: "experiments", id: "e1" }]);
    expect(app.requests).toHaveLength(1);
    expect((await app.collection("experiments").get("e1"))?.value).toEqual({
      ...PLANNED,
      status_note: "Concurrent status retained",
      description: "Concurrent description retained",
      updated_at: expect.any(String),
      feedback: [{ text: "Go", kind: "go", at: expect.any(String), by: "viewer@example.com" }],
    });
  });

  it("accepts an exact readout reserve and rejects one extra byte", () => {
    const readout = { summary: "", effect: 0, lower: -1, upper: 1, recommendation: "inconclusive" };
    fillSerializedRecord(readout, AB_TESTER_RECORD_RESERVES.readout, [[readout, "summary", 1600]]);
    const value = { ...RUNNING, readout },
      check = budgetChecks().recordBudgetIssue;
    expect(check(value)).toBe("");
    const over = { ...value, readout: { ...readout, summary: readout.summary + "x" } };
    expect(jsonBytes(over.readout)).toBe(AB_TESTER_RECORD_RESERVES.readout + 1);
    expect(check(over)).toContain("readout exceeds its record reserve");
  });

  it("accepts exact combined metadata and rejects one extra byte", () => {
    const properties = AB_TESTER_EXPERIMENT_SCHEMA.properties;
    const metadataSchema = {
      type: "object",
      properties: Object.fromEntries(
        Object.entries(properties).filter(
          ([key]) =>
            !["plan", "approved_plan"].includes(key) && !(key in AB_TESTER_RECORD_RESERVES),
        ),
      ),
    };
    const metadata = schemaAsciiMaximum(metadataSchema) as Record<string, unknown>;
    const characters = Array.from(metadata.title as string);
    let remaining = AB_TESTER_RECORD_RESERVES.metadata - jsonBytes(metadata);
    for (let i = 0; remaining > 0 && i < characters.length; i++) {
      const extra = Math.min(3, remaining);
      characters[i] = extra === 3 ? String.fromCodePoint(0x10000) : extra === 2 ? "界" : "é";
      remaining -= extra;
    }
    metadata.title = characters.join("");
    expect(jsonBytes(metadata)).toBe(AB_TESTER_RECORD_RESERVES.metadata);
    const value = { ...metadata, plan: PLAN, approved_plan: PLAN },
      check = budgetChecks().recordBudgetIssue;
    expect(check(value)).toBe("");
    const index = characters.findIndex((character) => character === "x");
    expect(index).toBeGreaterThanOrEqual(0);
    characters[index] = "é";
    const overMetadata = { ...metadata, title: characters.join("") };
    expect(jsonBytes(overMetadata)).toBe(AB_TESTER_RECORD_RESERVES.metadata + 1);
    expect(check({ ...overMetadata, plan: PLAN, approved_plan: PLAN })).toContain(
      "metadata exceeds its record reserve",
    );
  });

  it.each(["turn-off", "breach"])(
    "rechecks %s before a definite-refusal Go Retry",
    async (condition) => {
      const app = startTester({
        request: () =>
          Promise.reject(Object.assign(new Error("Click again"), { code: "PERMISSION_DENIED" })),
      });
      await app.load({ experiments: { e1: { ...RUNNING, stage: "planned" } } });
      button("Go: approve this plan").click();
      await waitFor(() => expect(document.body.textContent).toContain("Retry"));
      if (condition === "turn-off")
        await app.update("tasks", "shutdown", {
          ...TASK,
          kind: "kill",
          status: "running",
          to_percentage: 0,
        });
      else
        await app.update("experiments", "e1", {
          ...RUNNING,
          stage: "planned",
          guardrail_status: "awaiting_approval",
        });
      await waitFor(() => expect(button("Retry").disabled).toBe(true));
      button("Retry").disabled = false;
      button("Retry").click();
      await new Promise((resolve) => {
        setTimeout(resolve, 25);
      });
      expect(app.requests).toHaveLength(1);
    },
  );

  it.each(["found", "empty", "empty-blocked"])(
    "reconciles uncertain Go without fresh approval (%s)",
    async (mode) => {
      let calls = 0;
      const app = startTester({
        request: () =>
          ++calls === 1
            ? Promise.reject(
                Object.assign(new Error("Receipt lost"), { operationId: "original-go-operation" }),
              )
            : Promise.resolve({ actionId: "recovered-go" }),
        progress: async () => ({
          items:
            mode === "found"
              ? [
                  {
                    id: "original-go",
                    action: "start_experiment",
                    status: "running",
                    params: app.requests[0].params,
                  },
                ]
              : [],
        }),
      });
      await app.load({ experiments: { e1: PLANNED } });
      button("Go: approve this plan").click();
      await waitFor(() => expect(document.body.textContent).toContain("may have been accepted"));
      if (mode !== "empty") fill("fb-plan", "Change the guardrail setting");
      if (mode === "found") {
        await app.update("experiments", "e1", { ...PLANNED, plan: { ...PLAN, revision: 2 } });
        app.writes.splice(0);
      }
      expect(button("Retry").disabled).toBe(false);
      button("Retry").click();
      await waitFor(() => expect(app.progressReads).toHaveLength(1));
      if (mode === "found") {
        await waitFor(() =>
          expect(document.body.textContent).toContain("Recovered the original Go request"),
        );
        expect(app.requests).toHaveLength(1);
        expect((document.getElementById("fb-plan") as HTMLTextAreaElement).value).toBe(
          "Change the guardrail setting",
        );
      } else {
        if (mode === "empty-blocked") {
          await waitFor(() =>
            expect(document.body.textContent).toContain("Clear the feedback to retry, or reload"),
          );
          expect(app.requests).toHaveLength(1);
          expect(app.writes).toEqual([]);
          fill("fb-plan", "");
          button("Retry").click();
          await waitFor(() => expect(app.progressReads).toHaveLength(2));
        }
        await waitFor(() => expect(app.requests).toHaveLength(2));
        expect(app.requests[1].params).toEqual(app.requests[0].params);
        expect(app.requests[1].options).toEqual({ idempotencyKey: "original-go-operation" });
        await waitFor(() =>
          expect(document.body.textContent).toContain("Recovered the original Go request"),
        );
      }
      expect(app.writes).toEqual([]);
    },
  );

  it("fits copied CJK evidence notes without changing source references or notes", async () => {
    const evidence = [
      { title: "Source one", session_id: "s1", note: "界".repeat(250) },
      { title: "Source two", session_id: "s2", note: "界".repeat(250) },
    ];
    const original = JSON.parse(JSON.stringify(evidence)) as typeof evidence;
    expect(jsonBytes(evidence)).toBeGreaterThan(AB_TESTER_RECORD_RESERVES.evidence);
    const suggestion = { title: "Synthetic A/B test", status: "open", evidence };
    const app = startTester();
    await app.load({ suggestions: { s1: suggestion } });
    button("Test this").click();
    await waitFor(() => expect(app.requests[0]?.action).toBe("evaluate_experiment"));
    const created = app.writes.find((write) => write.collection === "experiments")!.value as {
      evidence: typeof evidence;
    };
    expect(jsonBytes(created.evidence)).toBeLessThanOrEqual(AB_TESTER_RECORD_RESERVES.evidence);
    expect(created.evidence.map((item) => item.session_id)).toEqual(["s1", "s2"]);
    expect(created.evidence.map((item) => item.title)).toEqual(original.map((item) => item.title));
    created.evidence.forEach((item, index) =>
      expect(original[index].note.startsWith(item.note)).toBe(true),
    );
    expect(evidence).toEqual(original);
    await waitFor(() => expect(app.writes).toHaveLength(2));
    expect((await app.collection("suggestions").get("s1"))?.value).toEqual({
      ...suggestion,
      status: "picked",
      updated_at: expect.any(String),
    });
  });

  it("does not allow read-only viewers to request or write", async () => {
    const app = startTester({ readOnly: true });
    await app.load({ experiments: { e1: PLANNED } });
    expect(button("Go: approve this plan").disabled).toBe(true);
    expect(button("Go: approve this plan").title).toBe("Read-only access");
    button("Go: approve this plan").click();
    expect(app.requests).toEqual([]);
    expect(app.writes).toEqual([]);
  });
});
