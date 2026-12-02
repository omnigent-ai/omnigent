import { createHash } from "node:crypto";

import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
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
  kind: "promote",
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
  fastWalks = false,
  request,
  htmlOverride,
  createHook,
  replaceHook,
}: {
  preview?: boolean;
  /** Every action request is refused, as when the click that sent it was too long ago. */
  refuseRequests?: boolean;
  /** Shorten page-walk pacing so a test can exercise a subsequent poll. */
  fastWalks?: boolean;
  htmlOverride?: string;
  createHook?: (
    name: string,
    value: unknown,
    options: { id?: string; idempotencyKey?: string },
    create: (value: unknown, options: { id?: string }) => Promise<TemplateDoc>,
  ) => Promise<TemplateDoc>;
  replaceHook?: (
    name: string,
    id: string,
    value: unknown,
    replace: (id: string, value: unknown, options?: WriteOptions) => Promise<TemplateDoc>,
    options?: WriteOptions,
  ) => Promise<TemplateDoc>;
  request?: (
    action: string,
    options: { idempotencyKey?: string } | undefined,
  ) => Promise<{ actionId: string }>;
} = {}) {
  const { listeners, writes, pages, failing, collection: rawCollection } = recordingCollections();
  const deletions: { collection: string; id: string }[] = [];
  const deleted = new Set<string>();
  const conflicts: { collection: string; id: string }[] = [];
  let revision = 1;
  const collection = (name: string) => {
    const inner = rawCollection(name);
    const checkVersion = async (id: string, options?: WriteOptions) => {
      const current = deleted.has(name + "/" + id) ? null : await inner.get(id);
      if (options?.ifVersion && current?.version !== options.ifVersion) {
        conflicts.push({ collection: name, id });
        throw Object.assign(new Error("version conflict"), { code: "CONFLICT" });
      }
    };
    const checkedReplace = async (id: string, value: unknown, options?: WriteOptions) => {
      await checkVersion(id, options);
      const result = await inner.replace(id, value);
      result.version = `v${++revision}`;
      return result;
    };
    return {
      ...inner,
      create: (value: unknown, options: { id?: string; idempotencyKey?: string } = {}) =>
        createHook ? createHook(name, value, options, inner.create) : inner.create(value, options),
      replace: (id: string, value: unknown, options?: WriteOptions) =>
        replaceHook
          ? replaceHook(name, id, value, checkedReplace, options)
          : checkedReplace(id, value, options),
      get: (id: string) => (deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id)),
      delete: async (id: string, options?: WriteOptions) => {
        await checkVersion(id, options);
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
  const sourceHtml = htmlOverride ?? FEEDBACK_MINER_HTML;
  const html = fastWalks
    ? sourceHtml.replace(
        "walkEveryMs: 12000, walkDelayMs: index * 300",
        "walkEveryMs: 1, walkDelayMs: 0",
      )
    : sourceHtml;
  bootTemplatePage(html, client);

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
    conflicts,
    pages,
    failing,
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

  it("carries a suggestion's sources into the miner it creates", async () => {
    const { load, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: SUGGESTION } });
    await waitFor(() => expect(button("Mine this")).toBeDefined());
    button("Mine this")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[0]).toMatchObject({
      collection: "miners",
      op: "create",
      value: { sources_hint: SUGGESTION.sources_hint },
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
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "tasks",
      id: "t1",
      value: { response: { decision: "approve", text: "" } },
    });
    await waitFor(() => expect(document.body.textContent).not.toContain("Waiting on you"));
  });

  it("sends the SHA-256 digest of the exact question content", async () => {
    const { load, requests, ready } = startMiner();
    const task = {
      ...WAITING_TASK,
      ask: "Merge **café**?",
      detail: "🙂 detail",
      options: ["yes", "no"],
    };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, tasks: { t1: task } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    const question = JSON.stringify([
      task.status,
      task.title,
      task.kind,
      task.ask,
      task.detail,
      task.options,
      "",
    ]);
    const expected = createHash("sha256").update(question, "utf8").digest("hex");
    expect((requests[0].params as { question: string }).question).toBe(expected);
  });

  it("keeps explicit progress watches within 20 IDs after more than 20 requests", async () => {
    const { load, requests, actionWatches, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    // The fake admits more than the server's open-action cap to exercise batching.
    const tasks = Object.fromEntries(
      Array.from({ length: 21 }, (_, index) => [
        `t${index + 1}`,
        { ...WAITING_TASK, title: `Task ${index + 1}` },
      ]),
    );
    await load({ miners: { m1: MINING }, tasks });
    await waitFor(() => expect(document.querySelectorAll(".needs-item")).toHaveLength(21));
    for (let index = 1; index <= 21; index++) byId(`approve-t${index}`).click();
    await waitFor(() => expect(requests).toHaveLength(21));
    const active = () =>
      actionWatches.filter((watch) => !watch.disposed && watch.options.actionIds);
    await waitFor(() => expect(active()).toHaveLength(2));
    const pending = () => active().flatMap((watch) => watch.options.actionIds ?? []);
    const ids = Array.from({ length: 21 }, (_, index) => `a${index + 1}`);
    expect(actionWatches.every((watch) => (watch.options.actionIds?.length ?? 0) <= 20)).toBe(true);
    expect(pending().slice().sort()).toEqual(ids.slice().sort());
    const first = active()[0];
    const finished = first.options.actionIds ?? [];
    first.listener({
      status: "live",
      items: finished.map((id) => ({ id, action: "respond_to_task", status: "done" })),
    });
    expect(pending()).toEqual(ids.filter((id) => !finished.includes(id)));
    const last = active()[0];
    last.listener({
      status: "live",
      items: (last.options.actionIds ?? []).map((id) => ({
        id,
        action: "respond_to_task",
        status: "done",
      })),
    });
    expect(active()).toHaveLength(0);
    expect(actionWatches.every((watch) => (watch.options.actionIds?.length ?? 0) <= 20)).toBe(true);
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

  it("dismisses a theme from its card and lets it be tracked again", async () => {
    const { load, writes, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, themes: { th1: THEME } });
    await waitFor(() => expect(button("Dismiss")).toBeDefined());
    button("Dismiss")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "themes",
      op: "replace",
      id: "th1",
      value: { status: "dismissed" },
    });
    await waitFor(() => expect(button("Track again")).toBeDefined());
    button("Track again")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toMatchObject({ value: { status: "tracking" } });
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
    const { load, requests, ready } = startMiner();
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

  it("guards Dismiss and Track again while that theme's promotion is in flight", async () => {
    const { load, ready } = startMiner({
      request: () => new Promise(() => {}), // the promotion request never resolves
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: MINING }, themes: { th1: THEME } });
    await waitFor(() => expect(button("Draft spec")).toBeDefined());
    button("Draft spec")?.click();
    await waitFor(() => expect(button("Drafting…")?.disabled).toBe(true));
    expect(button("Dismiss")?.disabled).toBe(true);
    expect(button("Hill climber target")?.disabled).toBe(true);
    expect(button("Track again")).toBeUndefined();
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
    [1209600, "Every 2 weeks"],
  ])("labels a %i-second cadence as %s", async (cadence, label) => {
    const { load, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: { ...PLANNED, plan: { ...PLANNED.plan, cadence_s: cadence } } } });
    await waitFor(() => expect(document.body.textContent).toContain(label));
    expect(document.body.textContent).not.toContain("1 days");
  });

  it("offers Resume for a copied running miner but not one owned by this space", async () => {
    const { load, requests, ready } = startMiner();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ miners: { m1: { ...MINING, owner_space_id: "original-space" } } });
    await waitFor(() => expect(button("Resume")).toBeDefined());
    expect(button("Resume")?.disabled).toBe(false);
    expect(document.body.textContent).toContain(
      "Copied from another space. Resume continues the miner here.",
    );
    button("Resume")?.click();
    expect(requests).toMatchObject([{ action: "control_mining", params: { command: "resume" } }]);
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
    expect(evaluate?.description).toMatch(/re-read and re-check miner_id after conflicts/);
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
    expect(guide).toMatch(/`cadence_s` in seconds, default 604800/);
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
    expect(promoting).toMatch(/After Go the loop is the only writer of `themes`/);
    expect(promoting).toMatch(
      /sends the theme ID, mode and note to the loop with sys_session_send/,
    );
    expect(promoting).toMatch(/Before Go there is no loop/);
    expect(promoting).toMatch(/open a pull request containing it/);
    expect(promoting).toMatch(/the PR is not done when it is opened/);
    expect(promoting).toMatch(
      /ready-to-use description the person can paste into a Hill climber space/,
    );
    expect(promoting).toMatch(/Do not write into another space or start a climb there/);
    expect(promoting).toMatch(/Merging the spec PR[^.]*waits for the person's approval/);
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
      /Never store or repeat a person's name, email address, user ID, handle[^.]*or a verbatim private message/,
    );
    expect(guide).toMatch(/strip personal data/);
    expect(guide).toMatch(/short paraphrased examples with source references/);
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
    expect(action).toMatch(/pre-start if[\s\S]*params\.answer_id is missing[^.]*do not act/i);
    expect(action).toMatch(/if Go set an owner[^.]*owner checks[^.]*loop/i);
    expect(action).toMatch(/task ID and answer to the loop session/);
    expect(action).toMatch(/loop relays it to the worker/);
    expect(action).toMatch(/Do not send directly to the task's session/);
    expect(action).toMatch(/params has asked_at but the task does not/i);
    expect(action).toMatch(
      /both timestamps are absent, require params\.question to match the question digest/i,
    );
    expect(action).toMatch(/Leave the task waiting, add nothing to it and report `done`/);
    expect(action).toMatch(/ifVersion/);
    expect(action).toMatch(/response\.answer_id equals params\.answer_id/);
    expect(action).toMatch(/That question was already answered/);
    expect(action).toMatch(/only the person who started the miner/i);
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(/response\.answer_id[^.]*params\.answer_id/);
    expect(FEEDBACK_MINER_REVISION.guide).toMatch(/Set `asked_at` to a new ISO 8601 UTC timestamp/);
    const ownerSection = guide.slice(
      guide.indexOf("## Single-owner mining"),
      guide.indexOf("## Privacy"),
    );
    expect(ownerSection).toMatch(/Once `owner_session_id` is set[^.]*only that session/i);
    expect(ownerSection).toMatch(
      /Before Go[^.]*receiving space session[^.]*without an owner or loop/i,
    );
    expect(ownerSection).toMatch(/never message the source's loop/);
    expect(ownerSection).toMatch(
      /clear `cadence_timer_id` and `stall_timer_id` without calling sys_timer_cancel/,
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
    expect(checking).toMatch(/readable through the tools and MCP servers connected to this space/);
    expect(checking).toMatch(/sample read return usable items to classify/);
    expect(checking).toMatch(/`readable` or `unavailable` with a one-line note and `checked_at`/);
    expect(checking).toMatch(
      /Name every source that is not readable in the plan and `feasibility`/,
    );
    expect(checking).toMatch(/mark it `skipped`/);
    expect(checking).toMatch(/If no source is readable/);
    expect(checking).toMatch(/do not invent items or read sources through unrelated means/);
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
    expect(passing).toMatch(/never drop a counted mention because the cap is full/);
    expect(passing).toMatch(/\{at, period, value\}/);
    expect(passing).toMatch(/`trend` and `total`/);
    expect(passing).toMatch(/at most 3 paraphrased `examples`/);
    expect(guide).toMatch(/a failed pass re-reads them/);
    expect(passing).toMatch(/A pass reads and writes records only/);
  });
});

const FEEDBACK_MINER_MINER_SCHEMA_PROPERTIES = FEEDBACK_MINER_MINER_SCHEMA.properties as Record<
  string,
  unknown
>;
