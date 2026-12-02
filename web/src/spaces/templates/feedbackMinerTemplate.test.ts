import { createHash } from "node:crypto";

import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  applyRecordedDelta,
  FEEDBACK_MINER_GUIDE,
  FEEDBACK_MINER_HTML,
  FEEDBACK_MINER_MINER_SCHEMA,
  FEEDBACK_MINER_REVISION,
  FEEDBACK_MINER_THEME_SCHEMA,
} from "./feedbackMinerTemplate";
import {
  SERVER_SCHEMA_KEYWORDS,
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  type TemplateListener,
  type TemplateDoc,
} from "./templateTestKit";
import { spaceTemplate } from "./spaceTemplates";

const COLLECTIONS = ["miners", "suggestions", "sources", "themes", "tasks"] as const;
type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;
interface WriteOptions {
  ifVersion?: string;
  idempotencyKey?: string;
}

const SUGGESTION = {
  title: "Feedback about the reports feature",
  status: "open",
  description: "Reports complaints repeat across triage and the weekly sync.",
  sources_hint: ["support ticket queue", "chat channel"],
  evidence: [
    { session_id: "s1", title: "Triage the reports backlog", note: "Several export tickets" },
  ],
};

const PLANNED = {
  title: "Feedback about the reports feature",
  stage: "planned",
  source: "suggested",
  feasibility: {
    verdict: "feasible",
    checks: [{ label: "Ticket queue readable", status: "pass" }],
  },
  plan: {
    revision: 1,
    summary: "Weekly pass over the ticket queue and the channel.",
    cadence_s: 604800,
    max_themes: 24,
  },
};

const MINING = {
  ...PLANNED,
  stage: "mining",
  status_note: "Last pass: 3 themes tracked, 23 new mentions.",
};

const WAITING_TASK = {
  miner_id: "m1",
  title: "Merge the spec PR for scheduled-delivery failures",
  kind: "review",
  status: "needs_approval",
  ask: "Merge the spec pull request?",
};

const THEME = {
  miner_id: "m1",
  title: "Exported reports arrive incomplete",
  status: "tracking",
  trend: "rising",
  total: 33,
  counts: [
    { at: "2026-11-02T09:00:00Z", period: "W45", value: 3 },
    { at: "2026-11-09T09:00:00Z", period: "W46", value: 4 },
    { at: "2026-11-16T09:00:00Z", period: "W47", value: 6 },
  ],
  examples: [
    {
      source: "Support ticket queue",
      ref: "ticket from Nov 24",
      note: "An export was missing pages.",
    },
  ],
};

const READING_SOURCE = {
  miner_id: "m1",
  title: "Support ticket queue",
  kind: "support_tickets",
  location: "tickets filtered to the reports feature",
  tools: "issue tracker connection",
  check: {
    verdict: "readable",
    note: "Sample read returned 12 recent tickets.",
    checked_at: "2026-11-24T10:00:00Z",
  },
  checkpoint: "2026-11-23T09:00:00Z",
  last_pass: "2026-11-30T09:00:00Z",
  items_seen: 14,
  status: "active",
};

/** The host's refusal of an action that comes too long after a click. */
function gateRefusal() {
  return Object.assign(
    new Error("Omnigent runs an action only right after a click in the space."),
    {
      code: "PERMISSION_DENIED",
      operationId: "gate-operation",
    },
  );
}

function startMiner({
  preview = false,
  refuseRequests = false,
  request,
  htmlOverride,
  createHook,
}: {
  preview?: boolean;
  /** Every action request is refused, as when the click that sent it was too long ago. */
  refuseRequests?: boolean;
  htmlOverride?: string;
  createHook?: (
    name: string,
    value: unknown,
    options: { id?: string; idempotencyKey?: string },
    create: (value: unknown, options: { id?: string }) => Promise<TemplateDoc>,
  ) => Promise<TemplateDoc>;
  request?: (
    action: string,
    options: { idempotencyKey?: string } | undefined,
  ) => Promise<{ actionId: string }>;
} = {}) {
  const { listeners, writes, collection: rawCollection } = recordingCollections();
  const deletions: { collection: string; id: string }[] = [];
  const deleted = new Set<string>();
  let revision = 1;
  const collection = (name: string) => {
    const inner = rawCollection(name);
    const checkedReplace = async (id: string, value: unknown, options?: WriteOptions) => {
      const current = deleted.has(name + "/" + id) ? null : await inner.get(id);
      if (options?.ifVersion && current?.version !== options.ifVersion) {
        throw Object.assign(new Error("version conflict"), { code: "CONFLICT" });
      }
      const result = await inner.replace(id, value);
      result.version = `v${++revision}`;
      return result;
    };
    return {
      ...inner,
      create: (value: unknown, options: { id?: string; idempotencyKey?: string } = {}) =>
        createHook ? createHook(name, value, options, inner.create) : inner.create(value, options),
      replace: (id: string, value: unknown, options?: WriteOptions) =>
        checkedReplace(id, value, options),
      get: (id: string) => (deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id)),
      delete: async (id: string, options?: WriteOptions) => {
        const current = deleted.has(name + "/" + id) ? null : await inner.get(id);
        if (options?.ifVersion && current?.version !== options.ifVersion) {
          throw Object.assign(new Error("version conflict"), { code: "CONFLICT" });
        }
        await inner.delete();
        deletions.push({ collection: name, id });
        deleted.add(name + "/" + id);
        return { deleted: true };
      },
    };
  };
  let actionListener: TemplateListener | null = null;
  const watchOptions: { actionIds?: string[]; intervalMs?: number }[] = [];
  const actionWatches: {
    listener: TemplateListener;
    options: { actionIds?: string[] };
    disposed: boolean;
  }[] = [];
  /** Each request, with how many records the page had written before it. */
  const requests: { action: string; params: unknown; writesBefore: number }[] = [];
  const client = {
    context: {
      app: { id: "app1", name: "Feedback miner" },
      revisionId: "r1",
      viewer: { id: "1001", displayName: "viewer@example.com" },
      permissions: { writeData: true, publish: true },
      preview,
    },
    hasCapability: () => true,
    can: () => true,
    ui: { colorScheme: "light" },
    data: { collection },
    navigation: { openSession: () => Promise.resolve({ opened: true }) },
    agent: {
      request: (action: string, params: unknown, options?: { idempotencyKey?: string }) => {
        requests.push({ action, params, writesBefore: writes.length });
        if (request) return request(action, options);
        if (refuseRequests) return Promise.reject(gateRefusal());
        return Promise.resolve({ actionId: `a${requests.length}`, delivery: "sent" });
      },
      watch: (
        listener: TemplateListener,
        options: { actionIds?: string[]; intervalMs?: number },
      ) => {
        watchOptions.push(options);
        actionListener = listener;
        const watch = { listener, options, disposed: false };
        actionWatches.push(watch);
        return {
          dispose: () => {
            watch.disposed = true;
          },
          refresh: () => undefined,
        };
      },
    },
  };
  bootTemplatePage(htmlOverride ?? FEEDBACK_MINER_HTML, client);

  /** Stores the records so the page can read them back, then sends its first snapshots. */
  const load = async (records: Records = {}) => {
    const seeded = await Promise.all(
      COLLECTIONS.map((name) =>
        Promise.all(
          Object.entries(records[name] ?? {}).map(([docId, value]) =>
            collection(name).create(value, { id: docId }),
          ),
        ),
      ),
    );
    // Seeding is not the page's doing.
    writes.splice(0);
    COLLECTIONS.forEach((name, index) =>
      listeners[name]?.({ status: "live", items: seeded[index], nextCursor: null } as never),
    );
  };
  const finishActions = () =>
    actionListener?.({
      status: "live",
      items: requests
        .map((entry, index) => ({
          id: `a${index + 1}`,
          action: entry.action,
          params: entry.params,
          status: "done",
        }))
        .filter((action) => watchOptions.at(-1)?.actionIds?.includes(action.id)),
    });
  return {
    load,
    writes,
    requests,
    deletions,
    listeners,
    collection,
    watchOptions,
    actionWatches,
    finishActions,
    ready: () => COLLECTIONS.every((name) => listeners[name] !== undefined),
  };
}

const button = (label: string) =>
  [...document.querySelectorAll("button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  ) as HTMLButtonElement | undefined;

const byId = (elementId: string) => document.getElementById(elementId) as HTMLElement;

function typeInto(selector: string, value: string) {
  const field = document.querySelector(selector) as HTMLTextAreaElement;
  field.value = value;
  field.dispatchEvent(new Event("input"));
}

afterEach(async () => {
  document.body.replaceChildren();
  // Lets a render the last page queued find its document gone.
  await new Promise((resolve) => {
    setTimeout(resolve, 30);
  });
});

describe("feedback miner template", () => {
  it("asks what to listen to, writes nothing, and scans sessions when asked", async () => {
    const { load, writes, requests, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("What should we listen to?"));
    expect(document.body.textContent).toContain(
      "People with access to this space can see the suggestions and the session details they cite.",
    );
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(writes).toHaveLength(0);
    button("Scan recent sessions")?.click();
    expect(requests).toEqual([{ action: "scan_sessions", params: {}, writesBefore: 0 }]);
  });

  it("mines a picked suggestion: creates the one area, then requests its source check", async () => {
    const attempts: { value: unknown; key: string | undefined }[] = [];
    let saved: TemplateDoc | undefined;
    const htmlOverride = FEEDBACK_MINER_HTML.replace(
      "const nowIso = () => new Date().toISOString();",
      "let testClock = 0; const nowIso = () => new Date(1700000000000 + testClock++ * 1000).toISOString();",
    );
    const { load, writes, requests, ready } = startMiner({
      htmlOverride,
      createHook: async (name, value, options, create) => {
        if (name !== "miners") return create(value, options);
        attempts.push({ value: JSON.parse(JSON.stringify(value)), key: options.idempotencyKey });
        if (!saved) {
          saved = await create(value, options);
          throw Object.assign(new Error("lost receipt"), {
            code: "DEADLINE_EXCEEDED",
            operationId: options.idempotencyKey,
          });
        }
        return saved;
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: SUGGESTION } });

    await waitFor(() => expect(button("Mine this")).toBeDefined());
    button("Mine this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(attempts).toHaveLength(2);
    expect(attempts[0].key).toBeTruthy();
    expect(attempts[1]).toEqual(attempts[0]);
    expect(writes[0]).toMatchObject({
      collection: "miners",
      op: "create",
      value: {
        title: SUGGESTION.title,
        stage: "new",
        source: "suggested",
        sources_hint: SUGGESTION.sources_hint,
      },
    });
    // Requested right after the create, before the suggestion is marked picked.
    expect(requests).toEqual([
      {
        action: "evaluate_sources",
        params: { miner_id: writes[0].id, request_id: expect.any(String) },
        writesBefore: 1,
      },
    ]);
    expect(writes[1]).toMatchObject({
      collection: "suggestions",
      op: "replace",
      id: "g1",
      value: { status: "picked" },
    });
  });

  it("retires a lost area create once its record is observed and permits a fresh area", async () => {
    const attempts: { id?: string; key?: string; title: string }[] = [];
    let committed: TemplateDoc | undefined;
    const { load, listeners, requests, ready } = startMiner({
      createHook: async (name, value, options, create) => {
        if (name !== "miners") return create(value, options);
        attempts.push({
          id: options.id,
          key: options.idempotencyKey,
          title: (value as { title: string }).title,
        });
        const result = await create(value, options);
        if (!committed) {
          committed = result;
          throw Object.assign(new Error("receipt lost"), {
            code: "DEADLINE_EXCEEDED",
            operationId: options.idempotencyKey,
          });
        }
        return result;
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: SUGGESTION } });
    await waitFor(() => expect(button("Mine this")).toBeDefined());
    button("Mine this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(committed).toBeDefined();
    listeners.miners?.({ status: "live", items: [committed!], nextCursor: null } as never);
    await waitFor(() => expect(button("Pick a different area")).toBeDefined());
    button("Pick a different area")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(document.querySelector("#own-title")).not.toBeNull());
    typeInto("#own-title", "A fresh area");
    expect(button("Mine this area")?.disabled).toBe(false);
    expect(attempts[0].id).toBe(attempts[0].key);
    expect(attempts[0].id).toBeTruthy();
    button("Mine this area")?.click();
    await waitFor(() => expect(attempts).toHaveLength(2));
    expect(attempts[1].title).toBe("A fresh area");
    expect(attempts[1].key).not.toBe(attempts[0].key);
    expect(attempts[1].id).not.toBe(attempts[0].id);
    await waitFor(() => expect(requests).toHaveLength(1));
  });

  it("sends Go before it saves the Go note", async () => {
    const { load, writes, requests, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: PLANNED } });

    await waitFor(() => expect(button("Go: start mining")).toBeDefined());
    expect(document.querySelectorAll("form")).toHaveLength(0);
    button("Go: start mining")?.click();

    expect(requests).toEqual([
      {
        action: "start_mining",
        params: { miner_id: "m1", plan_revision: 1, request_id: expect.any(String) },
        writesBefore: 0,
      },
    ]);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "miners",
      op: "replace",
      value: { feedback: [{ kind: "go", text: "Go", by: "viewer@example.com" }] },
    });
  });

  it("saves nothing when the host refuses a request, and asks for a fresh click", async () => {
    const { load, writes, requests, deletions, ready } = startMiner({ refuseRequests: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: PLANNED } });

    await waitFor(() => expect(button("Go: start mining")).toBeDefined());
    button("Go: start mining")?.click();

    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "That needs a fresh click. Press the button again.",
      ),
    );
    expect(requests).toHaveLength(1);
    expect(writes).toHaveLength(0);
    expect(button("Pick a different area")?.disabled).toBe(false);
    button("Pick a different area")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(deletions).toHaveLength(1));
  });

  it("revises the plan with the person's feedback and does not save a repeat of it", async () => {
    const { load, writes, requests, finishActions, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: PLANNED } });

    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Check the channel too");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    finishActions();

    await waitFor(() => expect(button("Revise plan with feedback")?.disabled).toBe(false));
    typeInto("#fb-plan", "Check the channel too");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });

    expect(requests.map((request) => request.params)).toEqual([
      {
        feedback: "Check the channel too",
        miner_id: "m1",
        plan_revision: 1,
        request_id: expect.any(String),
      },
      {
        feedback: "Check the channel too",
        miner_id: "m1",
        plan_revision: 1,
        request_id: expect.any(String),
      },
    ]);
    // The second, identical note was not appended.
    expect(writes).toHaveLength(1);
  });

  it("answers a task waiting on the person, then records the answer on the task", async () => {
    const { load, writes, requests, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, tasks: { t1: WAITING_TASK } });

    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(document.body.textContent).toContain("Merge the spec pull request?");
    button("Approve")?.click();

    expect(requests).toEqual([
      {
        action: "respond_to_task",
        params: {
          task_id: "t1",
          decision: "approve",
          text: "",
          asked_at: "",
          answer_id: expect.any(String),
          question: expect.stringMatching(/^[a-f0-9]{64}$/),
        },
        writesBefore: 0,
      },
    ]);
    expect((requests[0].params as { question: string }).question).toBe(
      createHash("sha256")
        .update(
          JSON.stringify([
            WAITING_TASK.status,
            WAITING_TASK.title,
            WAITING_TASK.kind,
            WAITING_TASK.ask,
            "",
            [],
            "",
          ]),
          "utf8",
        )
        .digest("hex"),
    );
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "tasks",
      id: "t1",
      value: { response: { decision: "approve", text: "" } },
    });
    await waitFor(() => expect(document.body.textContent).not.toContain("Waiting on you"));
  });

  it("watches its answered tasks' action progress by ID", async () => {
    const { load, requests, actionWatches, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      miners: { m1: MINING },
      tasks: { t1: WAITING_TASK, t2: { ...WAITING_TASK, title: "Another approval" } },
    });
    await waitFor(() => expect(document.querySelectorAll(".needs-item")).toHaveLength(2));
    byId("approve-t1").click();
    byId("approve-t2").click();
    await waitFor(() => expect(requests).toHaveLength(2));
    const active = () =>
      actionWatches.filter((watch) => !watch.disposed && watch.options.actionIds);
    await waitFor(() => expect(active()).toHaveLength(1));
    // The template-specific wiring: answered tasks are watched by ID, within the 20-ID cap.
    expect(active()[0].options.actionIds?.length).toBeLessThanOrEqual(20);
    expect([...(active()[0].options.actionIds ?? [])].sort()).toEqual(["a1", "a2"]);
    const ids = active()[0].options.actionIds ?? [];
    active()[0].listener({
      status: "live",
      items: ids.map((id) => ({ id, action: "respond_to_task", status: "done" })),
    });
    await waitFor(() => expect(active()).toHaveLength(0));
  });

  it("checks the scan hint's character schema before sending", async () => {
    const { load, requests, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Scan recent sessions")).toBeDefined());
    const hint = "a".repeat(501);
    typeInto("#scan-hint", hint);
    button("Scan recent sessions")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This is too long to send (1 character over)"),
    );
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#scan-hint") as HTMLInputElement).value).toBe(hint);
  });

  it("keeps an oversized answer from being sent or written", async () => {
    const { load, requests, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    const text = "🙂".repeat(2100);
    typeInto("#resp-t1", text);
    button("Approve")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("This is too long to send"));
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).value).toBe(text);
  });

  it("adds a seed theme from the page as a proposed theme", async () => {
    const { load, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING } });
    await waitFor(() => expect(document.querySelector("#theme-new")).not.toBeNull());
    typeInto("#theme-new", "Confusing date-range picker");
    button("Add")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "themes",
      op: "create",
      value: { miner_id: "m1", title: "Confusing date-range picker", status: "proposed" },
    });
  });

  it("requests a spec draft and a Hill climber target for a theme", async () => {
    const { load, requests, finishActions, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, themes: { th1: THEME } });
    await waitFor(() => expect(button("Draft spec")).toBeDefined());
    button("Draft spec")?.click();
    expect(requests).toEqual([
      {
        action: "promote_theme",
        params: { theme_id: "th1", mode: "spec" },
        writesBefore: 0,
      },
    ]);
    await waitFor(() => expect(button("Hill climber target")?.disabled).toBe(true));
    finishActions();
    await waitFor(() => expect(button("Hill climber target")?.disabled).toBe(false));
    button("Hill climber target")?.click();
    expect(requests[1]).toEqual({
      action: "promote_theme",
      params: { theme_id: "th1", mode: "target" },
      writesBefore: 0,
    });
  });

  it("shows sources with their check verdicts and checkpoints", async () => {
    const { load, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      miners: { m1: MINING },
      sources: {
        so1: READING_SOURCE,
        so2: {
          ...READING_SOURCE,
          title: "Usage dashboard",
          kind: "usage_data",
          check: {
            verdict: "unavailable",
            note: "The dashboard tool is not connected.",
            checked_at: "2026-11-24T10:00:00Z",
          },
          status: "skipped",
          checkpoint: undefined,
          last_pass: undefined,
          items_seen: undefined,
        },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Support ticket queue"));
    expect(document.body.textContent).toContain("Readable");
    expect(document.body.textContent).toContain("Not readable");
    expect(document.body.textContent).toContain("Resumes from its checkpoint after each pass.");
    expect(document.body.textContent).toContain("The dashboard tool is not connected.");
  });

  it("draws a theme's counts without freezing on constant values", async () => {
    const { load, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      miners: { m1: MINING },
      themes: {
        th1: {
          ...THEME,
          counts: [
            { at: "2026-11-09T09:00:00Z", period: "W46", value: 5 },
            { at: "2026-11-16T09:00:00Z", period: "W47", value: 5 },
          ],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-theme-chart] svg")).not.toBeNull());
    const chart = document.querySelector("[data-theme-chart] svg") as SVGElement;
    expect(chart.innerHTML).not.toMatch(/NaN|Infinity/);
    expect(document.body.textContent).toContain("5 last period · 33 total");
  });

  it("renders a theme count without a period label", async () => {
    const { load, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      miners: { m1: MINING },
      themes: {
        th1: {
          ...THEME,
          counts: [
            { at: "2026-11-09T09:00:00Z", value: 4 },
            { at: "2026-11-16T09:00:00Z", value: 6 },
          ],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-theme-chart] svg")).not.toBeNull());
    const chart = document.querySelector("[data-theme-chart] svg") as SVGElement;
    expect(chart.innerHTML).not.toMatch(/NaN|Infinity|undefined/);
    expect(document.body.textContent).toContain("6 last period · 33 total");
  });

  it("draws bars from zero on the kit's scale, so proportions stay honest", async () => {
    const { load, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      miners: { m1: MINING },
      themes: {
        th1: {
          ...THEME,
          counts: [
            { at: "2026-11-09T09:00:00Z", period: "W46", value: 3 },
            { at: "2026-11-16T09:00:00Z", period: "W47", value: 9 },
          ],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-theme-chart] svg")).not.toBeNull());
    const rects = [...document.querySelectorAll("[data-theme-chart] svg rect")];
    expect(rects).toHaveLength(2);
    const short = Number(rects[0].getAttribute("height"));
    const tall = Number(rects[1].getAttribute("height"));
    expect(tall).toBeGreaterThan(short * 2);
    // Bars share one baseline at zero instead of starting from the padded lower bound.
    const bottoms = rects.map(
      (rect) => Number(rect.getAttribute("y")) + Number(rect.getAttribute("height")),
    );
    expect(Math.max(...bottoms) - Math.min(...bottoms)).toBeLessThan(0.5);
    const plotBottom = 8 + (110 - 8 - 18);
    expect(bottoms[0]).toBeGreaterThan(plotBottom - 12);
  });

  it("keeps a timed-out control's Retry and disabled controls when a tasks snapshot arrives", async () => {
    const { load, listeners, requests, ready } = startMiner({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "ctl-op" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Stop")).toBeDefined());
    button("Stop")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Stop the miner and wrap up?"));
    button("Stop")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(button("Pause")?.disabled).toBe(true);
    listeners.tasks?.({
      status: "live",
      items: [{ id: "t1", version: "v2", value: WAITING_TASK }],
      nextCursor: null,
    } as never);
    await new Promise((resolve) => {
      setTimeout(resolve, 80);
    });
    // The uncertain control outcome keeps its lock: no second Stop can be sent.
    expect(button("Retry")).toBeDefined();
    expect(button("Retry")?.disabled).toBe(false);
    expect(button("Pause")?.disabled).toBe(true);
    expect(button("Stop")?.disabled).toBe(true);
    expect(requests).toHaveLength(1);
  });

  it("guards Dismiss and Track again while that theme's promotion is in flight, then restores", async () => {
    const { load, requests, finishActions, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, themes: { th1: THEME } });
    await waitFor(() => expect(button("Draft spec")).toBeDefined());
    button("Draft spec")?.click();
    await waitFor(() => expect(button("Drafting…")?.disabled).toBe(true));
    expect(button("Dismiss")?.disabled).toBe(true);
    expect(button("Hill climber target")?.disabled).toBe(true);
    // Once the promotion settles, the theme can still be dismissed and restored.
    finishActions();
    await waitFor(() => expect(button("Dismiss")?.disabled).toBe(false));
    button("Dismiss")?.click();
    await waitFor(() =>
      expect(writes.at(-1)).toMatchObject({
        collection: "themes",
        op: "replace",
        id: "th1",
        value: { status: "dismissed" },
      }),
    );
    await waitFor(() => expect(button("Track again")).toBeDefined());
    button("Track again")?.click();
    await waitFor(() =>
      expect(writes.at(-1)).toMatchObject({
        collection: "themes",
        id: "th1",
        value: { status: "tracking" },
      }),
    );
    expect(requests).toHaveLength(1);
  });

  it("shows the conversation in its own card with the latest 3 entries, and all after Show all", async () => {
    const { load, ready } = startMiner();
    const feedback = [
      { text: "Note 1", kind: "feedback" },
      { text: "Note 2", kind: "feedback" },
      { text: "<b>Note 3</b>", kind: "agent" },
      { text: "Note 4", kind: "go" },
      { text: "Note 5", kind: "feedback" },
    ];
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: { ...PLANNED, feedback } } });
    const card = () => document.querySelector('section[aria-label="Conversation"]') as HTMLElement;
    const entries = () => [...card().querySelectorAll(".item")].map((item) => item.textContent);
    await waitFor(() => expect(card()).not.toBeNull());
    const plan = document.querySelector("#fb-plan")?.closest(".card");
    expect(plan?.contains(card())).toBe(false);
    expect(entries()).toEqual(["Agent: <b>Note 3</b>", "You · said go: Note 4", "You: Note 5"]);
    expect(card().querySelector(".item b")).toBeNull();
    expect(button("Show all (5)")?.getAttribute("aria-expanded")).toBe("false");
    button("Show all (5)")?.click();
    await waitFor(() => expect(button("Show fewer")).toBeDefined());
    expect(entries()).toHaveLength(5);
  });

  it.each([
    [86400, "Every day"],
    [43200, "Every 12 hours"],
    [259200, "Every 3 days"],
  ])("labels a %i-second cadence as %s", async (cadence, label) => {
    const { load, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: { ...PLANNED, plan: { ...PLANNED.plan, cadence_s: cadence } } } });
    await waitFor(() => expect(document.body.textContent).toContain(label));
    expect(document.body.textContent).not.toContain("1 days");
  });

  it.each([
    {
      name: "a copied miner",
      owner_space_id: "original-space",
      copied: true,
    },
    {
      name: "a miner owned by this space",
      owner_space_id: "app1",
      copied: false,
    },
  ])(
    "shows adoption controls for $name only when it is copied",
    async ({ owner_space_id, copied }) => {
      const { load, requests, ready } = startMiner();
      await waitFor(() => expect(ready()).toBe(true));
      await load({ miners: { m1: { ...MINING, owner_space_id } } });
      await waitFor(() => expect(button("Pause")).toBeDefined());
      if (copied) {
        expect(button("Resume")?.disabled).toBe(false);
        expect(document.body.textContent).toContain(
          "Copied from another space. Resume continues the miner here.",
        );
        button("Resume")?.click();
        expect(requests).toMatchObject([
          { action: "control_mining", params: { command: "resume" } },
        ]);
      } else {
        expect(button("Resume")).toBeUndefined();
        expect(document.body.textContent).not.toContain("Copied from another space");
        expect(requests).toHaveLength(0);
      }
    },
  );

  it("refuses to dismiss a theme that still has a waiting question, and hides a dismissed theme's question", async () => {
    const { load, requests, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      miners: { m1: MINING },
      themes: {
        th1: THEME,
        th2: { ...THEME, id: "th2", title: "Dismissed theme", status: "dismissed" },
      },
      tasks: {
        t9: {
          ...WAITING_TASK,
          miner_id: "m1",
          theme_id: "th1",
          title: "Approve the merge for this theme",
        },
        t8: {
          ...WAITING_TASK,
          miner_id: "m1",
          theme_id: "th2",
          title: "Spec review for a dismissed theme",
        },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    // The live theme's question is answerable; the dismissed theme's question is retired: it
    // leaves "Waiting on you" and has no answer controls anywhere on the page.
    expect(byId("needs-t9")).not.toBeNull();
    expect(byId("needs-t8")).toBeNull();
    expect(byId("approve-t8")).toBeNull();
    expect(document.body.textContent).not.toContain(
      "Merge the spec pull request?Merge the spec pull request?",
    );
    // Dismissal waits until the theme's own questions are answered.
    const dismiss = button("Dismiss");
    expect(dismiss?.disabled).toBe(true);
    expect(dismiss?.title).toContain("waiting question");
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
  });

  it("shows an example miner in a template preview, with its controls off", async () => {
    const { load, writes, requests, ready } = startMiner({ preview: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("Example miner."));
    expect(document.body.textContent).toContain("Waiting on you (2)");
    expect(document.body.textContent).toContain("Exported reports arrive incomplete");
    expect(document.body.textContent).toContain("Not readable");
    expect(document.body.textContent).toContain("Scheduled delivery failures must be visible");
    expect(byId("needs-t5").textContent).toContain("Needs approval");
    expect(byId("needs-t6").textContent).toContain("Which theme");
    expect(button("Approve")?.disabled).toBe(true);
    expect(button("Pause")?.disabled).toBe(true);
    expect(button("Run a pass now")?.disabled).toBe(true);
    expect(button("Draft spec")?.disabled).toBe(true);
    await waitFor(() =>
      expect(document.querySelector('section[aria-label="Conversation"]')).not.toBeNull(),
    );
    // The example keeps three notes, so the conversation card shows them all.
    expect(document.querySelector('section[aria-label="Conversation"]')?.textContent).toContain(
      "Skip the usage dashboard",
    );
    expect(document.querySelector('section[aria-label="Conversation"]')?.textContent).toMatch(
      /said go: Go/,
    );
    expect(document.querySelector("[data-theme-chart] svg")).not.toBeNull();
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
  });
});

describe("feedback miner revision", () => {
  it("is registered in the gallery and bounded by the server's limits", () => {
    expect(spaceTemplate("feedback-miner")?.revision).toBe(FEEDBACK_MINER_REVISION);
    expect(new TextEncoder().encode(FEEDBACK_MINER_HTML).length).toBeLessThanOrEqual(1024 * 1024);
    expect(new TextEncoder().encode(FEEDBACK_MINER_GUIDE).length).toBeLessThanOrEqual(16 * 1024);
    expect(Object.keys(FEEDBACK_MINER_REVISION.collections).length).toBeLessThanOrEqual(16);
    expect(jsonBytes(FEEDBACK_MINER_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    expect(FEEDBACK_MINER_REVISION.actions?.length).toBeLessThanOrEqual(16);
    for (const action of FEEDBACK_MINER_REVISION.actions ?? []) {
      expect(action.description.length).toBeLessThanOrEqual(2000);
    }
  });

  it("keeps page polling within the space bridge's request budget", () => {
    // The bridge allows 240 requests per rolling minute and rejects excess with
    // RESOURCE_EXHAUSTED. Worst case from this page's actual watch options: first-page polls
    // for every collection, plus up to 9 continuation pages per walk, plus the kit's
    // action-progress watches (one always-on, and one per 20 in-flight tracked actions; the
    // interlocked controls bound in-flight answers, worst case here 40 tracked IDs).
    const minute = 60000;
    // The page reads one collection per COLLS entry; the first (the main record) polls fast.
    const pollBlocks = [
      ...FEEDBACK_MINER_HTML.matchAll(
        /intervalMs: index === 0 \? (\d+) : (\d+),[\s\S]*?walkEveryMs: (\d+)/g,
      ),
    ].map((match) => ({
      intervalMs: Number(match[1]),
      slowIntervalMs: Number(match[2]),
      walkEveryMs: Number(match[3]),
    }));
    expect(pollBlocks).toHaveLength(1);
    const watchOptions = [
      { intervalMs: pollBlocks[0].intervalMs, walkEveryMs: pollBlocks[0].walkEveryMs },
      ...Array.from({ length: 4 }, () => ({
        intervalMs: pollBlocks[0].slowIntervalMs,
        walkEveryMs: pollBlocks[0].walkEveryMs,
      })),
    ];
    const maxExtraPages = 9;
    const collectionReads = watchOptions.reduce(
      (sum, options) =>
        sum + minute / options.intervalMs + (minute / options.walkEveryMs) * maxExtraPages,
      0,
    );
    const progressWatches = minute / 4000 + Math.ceil(40 / 20) * (minute / 2500);
    const worstCase = collectionReads + progressWatches;
    expect(worstCase).toBeLessThanOrEqual(180);
    // The main record stays on the fast poll; the rest are spaced out.
    expect(watchOptions[0].intervalMs).toBe(3000);
    for (const options of watchOptions.slice(1)) expect(options.intervalMs).toBe(6000);
    for (const options of watchOptions) expect(options.walkEveryMs).toBe(60000);
  });

  it("uses only schema keywords the server accepts", () => {
    const schemas = [
      ...Object.values(FEEDBACK_MINER_REVISION.collections),
      ...(FEEDBACK_MINER_REVISION.actions ?? []).map((action) => action.params),
    ];
    for (const schema of schemas) {
      for (const keyword of schemaKeywords(schema)) {
        expect(SERVER_SCHEMA_KEYWORDS).toContain(keyword);
      }
    }
  });

  it("declares every action the page requests", () => {
    const requested = new Set(
      [...FEEDBACK_MINER_HTML.matchAll(/\bact\([^,]+, "([a-z_]+)"/g)].map((match) => match[1]),
    );
    expect([...requested].sort()).toEqual(
      FEEDBACK_MINER_REVISION.actions?.map((action) => action.name).sort(),
    );
  });

  it("keeps one miner per space and caps tracked themes on their open status", () => {
    expect(FEEDBACK_MINER_REVISION.constraints).toContainEqual(
      expect.objectContaining({
        name: "one_miner",
        kind: "max_records",
        collection: "miners",
        max: 1,
      }),
    );
    expect(FEEDBACK_MINER_REVISION.constraints).toContainEqual(
      expect.objectContaining({
        name: "tracked_themes",
        kind: "max_records",
        collection: "themes",
        max: 24,
        where: { status: "tracking" },
      }),
    );
    expect(FEEDBACK_MINER_REVISION.constraints).toContainEqual(
      expect.objectContaining({ name: "retained_themes", kind: "max_records", max: 100 }),
    );
    for (const collection of ["sources", "themes", "tasks"]) {
      expect(FEEDBACK_MINER_REVISION.constraints).toContainEqual(
        expect.objectContaining({
          kind: "reference",
          collection,
          field: "miner_id",
          target: "miners",
          on_delete: "cascade",
        }),
      );
    }
  });

  it("binds start approval to the miner and plan revision", () => {
    const action = FEEDBACK_MINER_REVISION.actions?.find((item) => item.name === "start_mining");
    const properties = action?.params?.properties as Record<string, unknown>;
    expect(properties.miner_id).toEqual({ type: "string", minLength: 1, maxLength: 100 });
    expect(properties.plan_revision).toEqual({ type: "number", minimum: 1 });
    for (const name of ["evaluate_sources", "revise_plan", "start_mining"]) {
      const params = FEEDBACK_MINER_REVISION.actions?.find((item) => item.name === name)?.params;
      expect((params?.properties as Record<string, unknown> | undefined)?.request_id).toEqual({
        type: "string",
        minLength: 1,
        maxLength: 100,
      });
      expect(params?.required ?? []).not.toContain("request_id");
    }
    expect(action?.params?.required ?? []).not.toContain("miner_id");
    expect(action?.params?.required ?? []).not.toContain("plan_revision");
    expect(action?.description).toMatch(
      /params\.miner_id and params\.plan_revision[^.]*does not match/,
    );
    expect(action?.description).toMatch(/plan changed[^.]*review/i);
    expect(action?.description).toMatch(/ifVersion/);
    const revise = FEEDBACK_MINER_REVISION.actions?.find((item) => item.name === "revise_plan");
    expect(revise?.description).toMatch(/miner_id or params\.plan_revision[^.]*does not match/);
    expect(revise?.description).toMatch(/if_version[^.]*conflict re-read and re-check the binding/);
    const evaluate = FEEDBACK_MINER_REVISION.actions?.find(
      (item) => item.name === "evaluate_sources",
    );
    expect(evaluate?.description).toMatch(/miner_id[^.]*does not match[^.]*leave it unchanged/);
    expect(evaluate?.description).toMatch(/re-reading and re-checking miner_id after conflicts/);
    // Planning actions refuse once mining has started: a delayed Revise or Evaluate that still
    // matches the record and revision must not drag a running miner back to planning.
    for (const name of ["evaluate_sources", "revise_plan"]) {
      const planning = FEEDBACK_MINER_REVISION.actions?.find((item) => item.name === name);
      expect(planning?.description).toMatch(
        /stage is already `mining`, `paused`[^.]*refuse without changing anything/,
      );
      expect(planning?.description).toMatch(/already running; pause or stop it first/);
      expect(planning?.description).toMatch(
        /Re-check the stage after any conditional-write conflict/,
      );
    }
    // The page itself never sends them once the stage has moved: the mining view has no
    // planning controls.
    const script = FEEDBACK_MINER_HTML.slice(
      FEEDBACK_MINER_HTML.indexOf("function renderMining"),
      FEEDBACK_MINER_HTML.indexOf("function sourcesCard"),
    );
    expect(script).not.toMatch(/evaluate_sources|revise_plan/);
  });

  it("runs the cadence and stall timers from the space session, and Pause and Stop cancel both", () => {
    const guide = FEEDBACK_MINER_GUIDE ?? "";
    const actionText = (name: string) =>
      FEEDBACK_MINER_REVISION.actions?.find((action) => action.name === name)?.description ?? "";
    const stallSection = guide.slice(
      guide.indexOf("## Checking for stalls"),
      guide.indexOf("## Conventions"),
    );
    expect(stallSection).toMatch(/sys_timer_set with `seconds` 3600, `repeat` true/);
    expect(stallSection).toMatch(/the loop session must not own it/);
    expect(stallSection).toMatch(/paused, stopped or done[^.]*cancel the timer/);
    expect(guide).toMatch(/`cadence_s` seconds, default 604800/);
    expect(guide).toMatch(/`cadence_timer_id`/);
    expect(guide).toMatch(/advance it only after a pass classifies the items it covers/);
    expect(actionText("start_mining")).toMatch(
      /in this session and not the loop session, set the cadence timer/,
    );
    expect(actionText("start_mining")).toMatch(
      /hourly stall check as the guide's "Checking for stalls" section says/,
    );
    expect(actionText("start_mining")).toMatch(
      /refuses intervals under 120 seconds[^.]*status_note/,
    );
    expect(actionText("control_mining")).toMatch(
      /cancel the cadence timer and the stall check's timer/,
    );
    expect(actionText("control_mining")).toMatch(/resume sets them again/);
    expect(actionText("mine_once")).toMatch(
      /Do not run while paused or while another pass is running/,
    );
    expect(FEEDBACK_MINER_MINER_SCHEMA_PROPERTIES).toMatchObject({
      cadence_timer_id: { type: "string", minLength: 1, maxLength: 100 },
      stall_timer_id: { type: "string", minLength: 1, maxLength: 100 },
    });
    // The timer tool refuses intervals over 1,000,000 seconds; the plan cannot promise one.
    const plan = (
      FEEDBACK_MINER_MINER_SCHEMA_PROPERTIES.plan as { properties: Record<string, unknown> }
    ).properties;
    expect(plan.cadence_s).toEqual({ type: "number", minimum: 120, maximum: 1000000 });
    expect(guide).toMatch(/1000000 \(the timer limit\)/);
    expect(actionText("start_mining")).toMatch(
      /refuses intervals under 120 seconds or above \n?1000000/,
    );
    expect(actionText("evaluate_sources")).toMatch(/between 120 and 1000000/);
  });

  it("promotes a theme into a spec PR or a paste-ready Hill climber target, never into another space", () => {
    const guide = FEEDBACK_MINER_GUIDE ?? "";
    const actionText = (name: string) =>
      FEEDBACK_MINER_REVISION.actions?.find((action) => action.name === name)?.description ?? "";
    const promoting = guide.slice(
      guide.indexOf("## Promoting a theme"),
      guide.indexOf("## Working in parallel"),
    );
    expect(promoting).toMatch(/draft the theme's `spec` as short markdown/);
    expect(promoting).toMatch(/the loop is the only agent-side writer of `themes`/);
    expect(promoting).toMatch(
      /sends the theme ID, mode and note to the loop with sys_session_send/,
    );
    expect(promoting).toMatch(/Before Go there is no loop/);
    expect(promoting).toMatch(/open a pull request containing it/i);
    expect(promoting).toMatch(/not done when opened/);
    expect(promoting).toMatch(
      /ready-to-use description the person can paste into a Hill climber space/,
    );
    expect(promoting).toMatch(/Do not write into another space or start a climb there/);
    expect(promoting).toMatch(/Merging the spec PR[^.]*waits for approval/);
    expect(promoting).toMatch(/promoted_spec/);
    expect(promoting).toMatch(/promoted_target/);
    const promote = actionText("promote_theme");
    expect(promote).toMatch(
      /After Go,[\s\S]*send the theme ID, mode and note to the loop session with sys_session_send/,
    );
    expect(promote).toMatch(/owner_space_id` is set and differs from this space, adopt the copy/);
    expect(promote).toMatch(/owner_session_id/);
    expect(promote).toMatch(/only the person who started the miner/);
    expect(promote).toMatch(/the loop is the only[\s\S]*writer of `themes`/);
    expect(promote).toMatch(/Before Go there is no loop/);
    expect(promote).toMatch(/`mode` `spec`/);
    expect(promote).toMatch(/`mode` `target`/);
    expect(promote).toMatch(/must not write into another space or/i);
    expect(promote).toMatch(/privacy rule/);
    expect(promote).toMatch(/before merging/);
    expect(FEEDBACK_MINER_THEME_SCHEMA.properties.spec).toEqual({
      type: "string",
      maxLength: 12000,
    });
    expect(FEEDBACK_MINER_THEME_SCHEMA.properties.target).toEqual({
      type: "string",
      maxLength: 4000,
    });
    expect(FEEDBACK_MINER_THEME_SCHEMA.properties.status).toEqual({
      type: "string",
      enum: ["tracking", "proposed", "promoted_spec", "promoted_target", "dismissed"],
    });
  });

  it("keeps personal data out of records, examples, specs and targets", () => {
    const guide = FEEDBACK_MINER_GUIDE ?? "";
    expect(guide).toMatch(/## Privacy/);
    expect(guide).toMatch(
      /Never store or repeat a person's name, email, user ID, handle[^.]*or a verbatim private message/,
    );
    expect(guide).toMatch(/Strip personal data from every item/);
    expect(guide).toMatch(/paraphrased examples with source references/);
    const actionText = (name: string) =>
      FEEDBACK_MINER_REVISION.actions?.find((action) => action.name === name)?.description ?? "";
    expect(actionText("evaluate_sources")).toMatch(/Follow the guide's privacy rule/);
    expect(actionText("promote_theme")).toMatch(/no names, emails or user IDs/);
    // Theme examples are paraphrased source references, not message contents or people.
    expect(
      Object.keys(FEEDBACK_MINER_THEME_SCHEMA.properties.examples.items.properties ?? {}),
    ).toEqual(["source", "ref", "note"]);
    expect(FEEDBACK_MINER_THEME_SCHEMA.properties.examples.maxItems).toBe(10);
  });

  it("routes task answers through the loop and handles pre-start answers itself", () => {
    const action =
      FEEDBACK_MINER_REVISION.actions?.find((item) => item.name === "respond_to_task")
        ?.description ?? "";
    const guide = FEEDBACK_MINER_GUIDE ?? "";
    expect(action).toMatch(/stage is `new`, `evaluating`, `planned` or `not_feasible`/);
    expect(action).toMatch(
      /no `owner_session_id`[^.]*receiving space session handles this answer itself/,
    );
    expect(action).toMatch(/no owner or loop is required/i);
    expect(action).toMatch(/For a pre-start[\s\S]*`params\.answer_id` is missing[^.]*do not act/i);
    expect(action).toMatch(/if Go set an owner[^.]*owner checks[^.]*loop/i);
    expect(action).toMatch(/task ID and answer to the loop session/);
    expect(action).toMatch(/loop relays it to the worker/);
    expect(action).toMatch(/Do not send directly to the task's session/);
    expect(action).toMatch(/params has asked_at but the task does not/i);
    expect(action).toMatch(
      /both timestamps are absent, require params\.question to match the question digest/i,
    );
    expect(action).toMatch(/Leave the task waiting, add nothing to it and report `done`/);
    expect(action).toMatch(/if_version/);
    expect(action).toMatch(/response\.answer_id equals params\.answer_id/);
    expect(action).toMatch(/That question was already answered/);
    expect(action).toMatch(/only the person who started the miner/i);
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(/response\.answer_id[^.]*params\.answer_id/);
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(/Set `asked_at` to a new ISO 8601 UTC timestamp/);
    // A dismissed theme retires its linked questions end to end.
    expect(action).toMatch(
      /If the task's theme is `dismissed`[^.]*report `done` naming the dismissal/,
    );
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(
      /refuses to dismiss a theme with linked unanswered tasks/,
    );
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(
      /`respond_to_task` refuses answers for a dismissed theme's tasks/,
    );
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(/retires its open work as `skipped`/);
    const ownerSection = guide.slice(
      guide.indexOf("## Single-owner mining"),
      guide.indexOf("## Privacy"),
    );
    expect(ownerSection).toMatch(/Once `owner_session_id` is set[^.]*only that session/i);
    expect(ownerSection).toMatch(/Before Go[^.]*receiving space session handles answers itself/i);
    expect(ownerSection).toMatch(/never message the source's loop/);
    expect(ownerSection).toMatch(
      /clear `cadence_timer_id` and `stall_timer_id` without sys_timer_cancel/,
    );
    expect(guide).toMatch(/not server-enforced/i);
  });

  it("checks each named source for readability before planning, and says which failed", () => {
    const guide = FEEDBACK_MINER_GUIDE ?? "";
    const evaluate =
      FEEDBACK_MINER_REVISION.actions?.find((item) => item.name === "evaluate_sources")
        ?.description ?? "";
    const checking = guide.slice(
      guide.indexOf("## Checking the sources"),
      guide.indexOf("## Collections"),
    );
    expect(checking).toMatch(/readable through the MCP servers and tools connected here/);
    expect(checking).toMatch(/sample read return usable items/);
    expect(checking).toMatch(/`readable` or `unavailable` with a note and `checked_at`/);
    expect(checking).toMatch(/Name every unreadable source in the plan and `feasibility`/);
    expect(checking).toMatch(/mark it `skipped`/);
    expect(checking).toMatch(/If none is readable/);
    expect(checking).toMatch(/do not invent items or read them through unrelated means/);
    expect(checking).toMatch(/Work read-only/);
    expect(evaluate).toMatch(/small sample read that returns usable items/);
    expect(evaluate).toMatch(/set its `check` verdict/);
    expect(evaluate).toMatch(/`reasons` and `unblockers`/);
  });

  it("runs bounded passes that advance each source's checkpoint", () => {
    const guide = FEEDBACK_MINER_GUIDE ?? "";
    const passing = guide.slice(
      guide.indexOf("## Running a pass"),
      guide.indexOf("## Promoting a theme"),
    );
    expect(passing).toMatch(/One pass at a time/);
    expect(passing).toMatch(/read items newer than its `checkpoint`/);
    expect(passing).toMatch(/Skip `skipped` sources/);
    expect(passing).toMatch(/status `proposed`[^.]*at least two items agree/);
    expect(passing).toMatch(/theme cap/);
    expect(passing).toMatch(/never drop a counted mention to make room/);
    expect(passing).toMatch(/\{at, period, value\}/);
    expect(passing).toMatch(/Recompute `trend`/);
    expect(passing).toMatch(/at most 3 paraphrased `examples`/);
    expect(guide).toMatch(/a failed pass re-reads them/);
    expect(passing).toMatch(/A pass reads and writes records only/);
    // Pass accounting is idempotent: deltas are recorded before they are applied, each theme
    // stamps the pass it last applied, and recovery re-applies recorded deltas only.
    expect(passing).toMatch(/Each pass carries a fresh `pass_id`/);
    expect(passing).toMatch(/record the pass's per-theme deltas on the miner as `pending_pass`/);
    expect(passing).toMatch(
      /a later pass in the same period adds its delta to the stored entry, never a second entry/,
    );
    expect(passing).toMatch(/A period with zero mentions still gets a 0 entry/);
    expect(passing).toMatch(
      /`total` is the independent all-time sum, unchanged when `counts` is compacted/,
    );
    expect(passing).toMatch(/compacted history is aggregated counts, not averages/);
    expect(passing).toMatch(/a theme already stamped with that `pass_id` is a no-op/);
    expect(passing).toMatch(/only after every touched theme is stamped/);
    expect(passing).toMatch(/recovery re-applies the recorded deltas/);
    expect(passing).toMatch(/never deltas recomputed from re-read items/);
    expect(passing).toMatch(/nothing changed; restart from the unchanged checkpoints/);
  });

  it("applies a recorded pass delta exactly once, so an interrupted pass keeps earlier counts", () => {
    // The review's sequence: a pass records 10, a second records 2 (total 12) and dies before
    // its checkpoint advances; recovery re-applies the recorded delta and must land on 12.
    const theme = {
      counts: [{ period: "W47", value: 10 }],
      total: 10,
      last_pass_id: "pass-1",
    };
    expect(applyRecordedDelta(theme, "pass-2", "W47", 2)).toBe("applied");
    expect(theme.counts).toEqual([{ period: "W47", value: 12 }]);
    expect(theme.total).toBe(12);

    // Recovery of the interrupted pass is a no-op: the delta is already applied and stamped.
    expect(applyRecordedDelta(theme, "pass-2", "W47", 2)).toBe("skipped");
    expect(theme.counts).toEqual([{ period: "W47", value: 12 }]);
    expect(theme.total).toBe(12);

    // A pass that died before stamping re-applies its recorded delta once, then is idempotent.
    const crashed = {
      counts: [{ period: "W47", value: 10 }],
      total: 10,
      last_pass_id: "pass-1",
    };
    expect(applyRecordedDelta(crashed, "pass-2", "W47", 2)).toBe("applied");
    expect(applyRecordedDelta(crashed, "pass-2", "W47", 2)).toBe("skipped");
    expect(crashed.counts).toEqual([{ period: "W47", value: 12 }]);
    expect(crashed.total).toBe(12);

    // A new period gets its own entry, and zero-mention passes still record a 0.
    expect(applyRecordedDelta(crashed, "pass-3", "W48", 4)).toBe("applied");
    expect(crashed.counts).toEqual([
      { period: "W47", value: 12 },
      { period: "W48", value: 4 },
    ]);
    expect(applyRecordedDelta(crashed, "pass-4", "W48", 0)).toBe("applied");
    expect(crashed.counts.at(-1)).toEqual({ period: "W48", value: 4 });
  });
});

const FEEDBACK_MINER_MINER_SCHEMA_PROPERTIES = FEEDBACK_MINER_MINER_SCHEMA.properties as Record<
  string,
  unknown
>;
