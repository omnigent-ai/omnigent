import { createHash } from "node:crypto";

import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  HILL_CLIMBER_CLIMBS_COLLECTION,
  HILL_CLIMBER_CLIMB_SCHEMA,
  HILL_CLIMBER_HTML,
  HILL_CLIMBER_REVISION,
  HILL_CLIMBER_TASK_SCHEMA,
} from "./hillClimberTemplate";
import {
  SERVER_SCHEMA_KEYWORDS,
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  type TemplateListener,
  type TemplateDoc,
} from "./templateTestKit";
import { SPACE_INTERACTION_HELPERS, SPACE_KIT_HELPERS } from "./templateKit";

const COLLECTIONS = ["climbs", "suggestions", "hypotheses", "tasks", "series"] as const;
type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;
interface WriteOptions {
  ifVersion?: string;
  idempotencyKey?: string;
}

const SUGGESTION = {
  title: "Wall time of the unit tests",
  status: "open",
  description: "You waited on the unit tests in several sessions; they take about 14 minutes.",
  metric: { name: "Wall time", unit: "min", direction: "lower" },
  evidence: [{ session_id: "s1", title: "Fix flaky unit tests", note: "Ran them 6 times" }],
};

const PLANNED = {
  title: "Wall time of the unit tests",
  stage: "planned",
  source: "suggested",
  metric: { name: "Wall time", unit: "min", direction: "lower", baseline: 14.2, target: 8 },
  feasibility: { verdict: "feasible", clear_metric: "yes", environment: "local" },
  plan: { revision: 1, summary: "Shard the slowest files to get from 14.2 to 8 minutes." },
};

const CLIMBING = {
  ...PLANNED,
  stage: "climbing",
  status_note: "Experiment 3 running.",
};

const WAITING_TASK = {
  climb_id: "c1",
  title: "Deploy the best build to staging",
  kind: "deploy",
  status: "needs_approval",
  ask: "Deploy branch **fast-tests** to staging?",
};

const PRIMARY_SERIES = {
  climb_id: "c1",
  name: "Wall time",
  unit: "min",
  direction: "lower",
  role: "primary",
  baseline: 14.2,
  target: 8,
  points: [
    { at: "2026-11-30T10:00:00Z", value: 14.2, label: "Baseline" },
    { at: "2026-11-30T11:00:00Z", value: 11.5, label: "Shard the slowest files" },
    { at: "2026-11-30T12:00:00Z", value: 12.1, label: "Share the database fixture" },
  ],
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

function startClimber({
  preview = false,
  refuseRequests = false,
  fastWalks = false,
  request,
  htmlOverride,
  createHook,
  replaceHook,
  loseDeleteReceipt = false,
}: {
  preview?: boolean;
  /** Every action request is refused, as when the click that sent it was too long ago. */
  refuseRequests?: boolean;
  /** Shorten page-walk pacing so a test can exercise a subsequent poll. */
  fastWalks?: boolean;
  htmlOverride?: string;
  loseDeleteReceipt?: boolean;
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
  const deleteOptions: (WriteOptions | undefined)[] = [];
  const deleted = new Set<string>();
  const conflicts: { collection: string; id: string }[] = [];
  let revision = 1;
  let dropDeleteReceipt = loseDeleteReceipt;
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
        deleteOptions.push(options);
        await checkVersion(id, options);
        const result = await inner.delete();
        deletions.push({ collection: name, id });
        deleted.add(name + "/" + id);
        if (name === "climbs" && dropDeleteReceipt) {
          dropDeleteReceipt = false;
          throw new Error("delete receipt lost");
        }
        return result;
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
      app: { id: "app1", name: "Hill climber" },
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
  const sourceHtml = htmlOverride ?? HILL_CLIMBER_HTML;
  const html = fastWalks
    ? sourceHtml.replace(
        "walkEveryMs: WALK_EVERY_MS, walkDelayMs: index * WALK_STAGGER_MS",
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
    deleteOptions,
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

describe("hill climber template", () => {
  it("asks what should get better, writes nothing, and scans sessions when asked", async () => {
    const { load, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("What should get better?"));
    expect(document.body.textContent).toContain(
      "People with access to this space can see the suggestions and the session details they cite.",
    );
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(writes).toHaveLength(0);
    button("Scan recent sessions")?.click();
    expect(requests).toEqual([{ action: "scan_sessions", params: {}, writesBefore: 0 }]);
  });

  it("climbs a picked suggestion: creates the one climb, then requests its evaluation", async () => {
    const attempts: { value: unknown; key: string | undefined }[] = [];
    let saved: TemplateDoc | undefined;
    const htmlOverride = HILL_CLIMBER_HTML.replace(
      "const nowIso = () => new Date().toISOString();",
      "let testClock = 0; const nowIso = () => new Date(1700000000000 + testClock++ * 1000).toISOString();",
    );
    const { load, writes, requests, ready } = startClimber({
      htmlOverride,
      createHook: async (name, value, options, create) => {
        if (name !== "climbs") return create(value, options);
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
    const suggestion = {
      ...SUGGESTION,
      evidence: SUGGESTION.evidence.map((item) => ({ ...item })),
    };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: suggestion } });

    await waitFor(() => expect(button("Climb this")).toBeDefined());
    button("Climb this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    suggestion.evidence[0].note = "Changed after the first attempt";
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(attempts).toHaveLength(2);
    expect(attempts[0].key).toBeTruthy();
    expect(attempts[1]).toEqual(attempts[0]);
    expect(writes[0]).toMatchObject({
      collection: "climbs",
      op: "create",
      value: {
        title: SUGGESTION.title,
        stage: "new",
        source: "suggested",
        metric: SUGGESTION.metric,
      },
    });
    // Requested right after the create, before the suggestion is marked picked.
    expect(requests).toEqual([
      {
        action: "evaluate_climb",
        params: { climb_id: writes[0].id, request_id: expect.any(String) },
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

  it("retires a lost target create once its record is observed and permits a fresh target", async () => {
    const attempts: { id?: string; key?: string; title: string }[] = [];
    let committed: TemplateDoc | undefined;
    const { load, listeners, requests, ready } = startClimber({
      createHook: async (name, value, options, create) => {
        if (name !== "climbs") return create(value, options);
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
    await waitFor(() => expect(button("Climb this")).toBeDefined());
    button("Climb this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(committed).toBeDefined();
    listeners.climbs?.({ status: "live", items: [committed!], nextCursor: null } as never);
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(document.querySelector("#own-title")).not.toBeNull());
    typeInto("#own-title", "A fresh target");
    expect(button("Climb this target")?.disabled).toBe(false);
    expect(attempts[0].id).toBe(attempts[0].key);
    expect(attempts[0].id).toBeTruthy();
    button("Climb this target")?.click();
    await waitFor(() => expect(attempts).toHaveLength(2));
    expect(attempts[1].title).toBe("A fresh target");
    expect(attempts[1].key).not.toBe(attempts[0].key);
    expect(attempts[1].id).not.toBe(attempts[0].id);
    await waitFor(() => expect(requests).toHaveLength(1));
  });

  it("does not resurrect a discarded target when its create receipt arrives late", async () => {
    let committed: TemplateDoc | undefined;
    let release: ((doc: TemplateDoc) => void) | undefined;
    const { load, listeners, writes, requests, ready } = startClimber({
      createHook: async (name, value, options, create) => {
        if (name !== "climbs") return create(value, options);
        committed = await create(value, options);
        return new Promise((resolve) => {
          release = resolve;
        });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: SUGGESTION } });
    await waitFor(() => expect(button("Climb this")).toBeDefined());
    button("Climb this")?.click();
    await waitFor(() => expect(committed).toBeDefined());
    listeners.climbs?.({ status: "live", items: [committed!], nextCursor: null } as never);
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(document.querySelector("#own-title")).not.toBeNull());
    release?.(committed!);
    await waitFor(() => expect(button("Climb this target")?.disabled).toBe(false));
    expect(requests).toHaveLength(0);
    expect(writes.filter((write) => write.collection === "suggestions")).toHaveLength(0);
    expect(document.body.textContent).toContain("What should get better?");
  });

  it("shows the conversation in its own card with the latest 3 entries, and all after Show all", async () => {
    const { load, listeners, ready } = startClimber();
    const feedback = [
      { text: "Note 1", kind: "feedback" },
      { text: "Note 2", kind: "feedback" },
      { text: "<b>Note 3</b>", kind: "agent" },
      { text: "Note 4", kind: "go" },
      { text: "Note 5", kind: "feedback" },
    ];
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, feedback } } });
    const card = () => document.querySelector('section[aria-label="Conversation"]') as HTMLElement;
    const entries = () => [...card().querySelectorAll(".item")].map((item) => item.textContent);
    await waitFor(() => expect(card()).not.toBeNull());
    const plan = document.querySelector("#fb-plan")?.closest(".card");
    expect(plan?.contains(card())).toBe(false);
    expect(plan?.nextElementSibling).toBe(card());
    expect(entries()).toEqual(["Agent: <b>Note 3</b>", "You · said go: Note 4", "You: Note 5"]);
    expect(card().querySelector(".item b")).toBeNull();
    expect(button("Show all (5)")?.getAttribute("aria-expanded")).toBe("false");
    button("Show all (5)")?.click();
    await waitFor(() => expect(button("Show fewer")).toBeDefined());
    expect(button("Show fewer")?.getAttribute("aria-expanded")).toBe("true");
    expect(entries()).toEqual([
      "You: Note 1",
      "You: Note 2",
      "Agent: <b>Note 3</b>",
      "You · said go: Note 4",
      "You: Note 5",
    ]);
    listeners.climbs?.({
      status: "live",
      items: [
        {
          id: "c1",
          version: "v2",
          value: { ...PLANNED, plan: { ...PLANNED.plan, summary: "Updated plan" }, feedback },
        },
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Updated plan"));
    expect(button("Show fewer")).toBeDefined();
    expect(entries()).toHaveLength(5);
    button("Show fewer")?.click();
    await waitFor(() => expect(button("Show all (5)")).toBeDefined());
    expect(entries()).toHaveLength(3);
  });

  it.each(["climbing", "paused", "done"])(
    "shows the conversation outside the collapsed plan when %s",
    async (stage) => {
      const { load, ready } = startClimber();
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        climbs: { c1: { ...CLIMBING, stage, feedback: [{ text: "Kept note", kind: "feedback" }] } },
      });
      const card = () => document.querySelector('section[aria-label="Conversation"]');
      await waitFor(() => expect(card()).not.toBeNull());
      const plan = [...document.querySelectorAll("details")].find((item) =>
        item.querySelector("summary")?.textContent?.startsWith("Plan"),
      );
      expect(plan).toBeDefined();
      expect(plan?.open).toBe(false);
      expect(plan?.contains(card())).toBe(false);
      expect(card()?.nextElementSibling?.contains(plan ?? null)).toBe(true);
      expect(card()?.querySelector("button")).toBeNull();
    },
  );

  it.each(["evaluating", "not_feasible"])("shows conversation on a %s climb", async (stage) => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: { ...PLANNED, stage, feedback: [{ text: "Context note", kind: "context" }] } },
    });
    await waitFor(() =>
      expect(document.querySelector('section[aria-label="Conversation"]')?.textContent).toContain(
        "Context note",
      ),
    );
  });

  it.each(["planned", "climbing"])("hides the empty conversation card when %s", async (stage) => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, stage } } });
    await waitFor(() => expect(document.querySelector(".stepper")).not.toBeNull());
    expect(document.querySelector('section[aria-label="Conversation"]')).toBeNull();
  });

  it("sends Go before it saves the Go note", async () => {
    const { load, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });

    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    expect(document.querySelectorAll("form")).toHaveLength(0);
    button("Go: start climbing")?.click();

    expect(requests).toEqual([
      {
        action: "start_climb",
        params: { climb_id: "c1", plan_revision: 1, request_id: expect.any(String) },
        writesBefore: 0,
      },
    ]);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "climbs",
      op: "replace",
      value: { feedback: [{ kind: "go", text: "Go", by: "viewer@example.com" }] },
    });
  });

  it("keeps Go compatible with a plan without a revision", async () => {
    const { load, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, plan: { summary: "Older plan" } } } });
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    button("Go: start climbing")?.click();
    expect(requests).toEqual([
      {
        action: "start_climb",
        params: { climb_id: "c1", request_id: expect.any(String) },
        writesBefore: 0,
      },
    ]);
  });

  it("saves nothing when the host refuses a request, and asks for a fresh click", async () => {
    const { load, writes, requests, deletions, ready } = startClimber({ refuseRequests: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });

    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    button("Go: start climbing")?.click();

    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "That needs a fresh click. Press the button again.",
      ),
    );
    expect(requests).toHaveLength(1);
    expect(writes).toHaveLength(0);
    expect(button("Pick a different target")?.disabled).toBe(false);
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(deletions).toHaveLength(1));
  });

  it("revises the plan with the person's feedback and does not save a repeat of it", async () => {
    const { load, writes, requests, finishActions, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });

    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Use 5 runs, not 3");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    finishActions();

    await waitFor(() => expect(button("Revise plan with feedback")?.disabled).toBe(false));
    typeInto("#fb-plan", "Use 5 runs, not 3");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });

    expect(requests.map((request) => request.params)).toEqual([
      {
        feedback: "Use 5 runs, not 3",
        climb_id: "c1",
        plan_revision: 1,
        request_id: expect.any(String),
      },
      {
        feedback: "Use 5 runs, not 3",
        climb_id: "c1",
        plan_revision: 1,
        request_id: expect.any(String),
      },
    ]);
    expect((requests[0].params as { request_id: string }).request_id).not.toBe(
      (requests[1].params as { request_id: string }).request_id,
    );
    // The second, identical note was not appended.
    expect(writes).toHaveLength(1);
  });

  it("keeps explicit progress watches within 20 IDs after more than 20 requests", async () => {
    const { load, requests, actionWatches, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    // The fake admits more than the server's open-action cap to exercise batching.
    const tasks = Object.fromEntries(
      Array.from({ length: 21 }, (_, index) => [
        `t${index + 1}`,
        { ...WAITING_TASK, title: `Task ${index + 1}` },
      ]),
    );
    await load({ climbs: { c1: CLIMBING }, tasks });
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

  it("keeps known later-page tasks and series when a continuation read fails", async () => {
    const { load, listeners, pages, collection, ready } = startClimber({ fastWalks: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING } });
    const task = await collection("tasks").create(WAITING_TASK, { id: "t1" });
    const series = await collection("series").create(PRIMARY_SERIES, { id: "s1" });
    pages.tasks = { p2: { items: [task], nextCursor: null } };
    pages.series = { p2: { items: [series], nextCursor: null } };
    listeners.tasks?.({ status: "live", items: [], nextCursor: "p2" } as never);
    listeners.series?.({ status: "live", items: [], nextCursor: "p2" } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    await waitFor(() => expect(document.body.textContent).toContain("Best Wall time"));
    let failures = 0;
    for (const name of ["tasks", "series"]) {
      Object.defineProperty(pages[name], "p2", {
        get: () => {
          failures += 1;
          return new Error("offline");
        },
      });
    }
    listeners.tasks?.({ status: "live", items: [], nextCursor: "p2" } as never);
    listeners.series?.({ status: "live", items: [], nextCursor: "p2" } as never);
    await waitFor(() => expect(failures).toBe(2));
    await new Promise((resolve) => {
      setTimeout(resolve, 60);
    });
    expect(document.body.textContent).toContain("Waiting on you (1)");
    expect(document.body.textContent).toContain("Best Wall time");
    // A complete snapshot, unlike a failed page, establishes a deletion.
    listeners.tasks?.({ status: "live", items: [], nextCursor: null } as never);
    listeners.series?.({ status: "live", items: [], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).not.toContain("Waiting on you (1)"));
    expect(await collection("tasks").get("t1")).not.toBeNull();
    expect(document.body.textContent).not.toContain("Best Wall time11.5 min");
  });

  it("configures suggestion capacity and records dismissal", async () => {
    const rule = HILL_CLIMBER_REVISION.constraints?.find(
      (item) => item.name === "some_suggestions",
    );
    expect(rule).toMatchObject({ kind: "max_records", max: 30, where: { status: "open" } });
    expect(HILL_CLIMBER_REVISION.constraints).toContainEqual(
      expect.objectContaining({ name: "retained_suggestions", max: 100 }),
    );
    const { load, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: SUGGESTION } });
    await waitFor(() => expect(button("Dismiss")).toBeDefined());
    button("Dismiss")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      op: "replace",
      id: "g1",
      value: { status: "dismissed" },
    });
  });

  it("trims feedback to fit the document byte limit", async () => {
    const { load, writes, requests, finishActions, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    const notes = [
      ...Array.from({ length: 8 }, (_, index) => `${index}` + "x".repeat(3999)),
      "😀".repeat(1000),
    ];
    const sendNote = async (index: number): Promise<void> => {
      if (index === notes.length) return;
      await waitFor(() => expect(button("Revise plan with feedback")?.disabled).toBe(false));
      typeInto("#fb-plan", notes[index]);
      button("Revise plan with feedback")?.click();
      await waitFor(() => expect(writes).toHaveLength(index + 1));
      expect(jsonBytes(writes[index].value)).toBeLessThanOrEqual(26624);
      const feedback = (writes[index].value as { feedback: { text: string }[] }).feedback;
      expect(feedback.at(-1)?.text).toBe(notes[index]);
      await waitFor(() => expect(requests).toHaveLength(index + 1));
      finishActions();
      await sendNote(index + 1);
    };
    await sendNote(0);
    expect(
      (writes[notes.length - 1].value as { feedback: unknown[] }).feedback.length,
    ).toBeLessThan(notes.length);
  });

  it("shortens a multibyte note when the rest of the climb nearly fills the record", async () => {
    const { load, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    const largePlan = {
      ...PLANNED,
      plan: {
        markdown: "p".repeat(12000),
        loop: Array(20).fill("l".repeat(500)),
        risks: Array(6).fill("r".repeat(500)),
      },
    };
    await load({ climbs: { c1: largePlan } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    const note = "😀".repeat(1000);
    typeInto("#fb-plan", note);
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    const saved = writes[0].value as { feedback: { text: string }[] };
    expect(jsonBytes(saved)).toBeLessThanOrEqual(26624);
    expect(saved.feedback[0].text.length).toBeGreaterThan(0);
    expect(saved.feedback[0].text.length).toBeLessThan(note.length);
    expect(note.startsWith(saved.feedback[0].text)).toBe(true);
  });

  it("retains a feedback draft on a failed save and retries without another action", async () => {
    const { load, writes, requests, failing, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    failing.climbs = 1;
    typeInto("#fb-plan", "Keep my note");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect((document.querySelector("#fb-plan") as HTMLTextAreaElement).value).toBe("Keep my note");
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(requests).toHaveLength(1);
    await waitFor(() =>
      expect((document.querySelector("#fb-plan") as HTMLTextAreaElement).value).toBe(""),
    );
  });

  it.each(["unchanged", "changed", "completed"])(
    "retries saving an accepted task answer without sending another action (question: %s)",
    async (state) => {
      const changed = state === "changed";
      let armConflict = false;
      let injected = false;
      const firstAskedAt = "2026-11-01T10:00:00Z";
      const secondAskedAt = "2026-11-01T11:00:00Z";
      const { load, writes, requests, failing, collection, conflicts, ready } = startClimber({
        replaceHook: async (name, id, value, replace, options) => {
          if (
            changed &&
            armConflict &&
            !injected &&
            name === "tasks" &&
            (value as { response?: unknown }).response
          ) {
            injected = true;
            await replace(id, {
              ...WAITING_TASK,
              ask: "Approve the new plan?",
              asked_at: secondAskedAt,
            });
          }
          return replace(id, value, options);
        },
      });
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        climbs: { c1: CLIMBING },
        tasks: { t1: { ...WAITING_TASK, asked_at: firstAskedAt } },
      });
      await waitFor(() => expect(button("Approve")).toBeDefined());
      failing.tasks = 1;
      button("Approve")?.click();
      await waitFor(() => expect(button("Retry")).toBeDefined());
      expect(requests).toHaveLength(1);
      if (changed) armConflict = true;
      if (state === "completed") {
        const answerId = (requests[0].params as { answer_id: string }).answer_id;
        await collection("tasks").replace("t1", {
          ...WAITING_TASK,
          asked_at: firstAskedAt,
          status: "done",
          response: { decision: "approve", text: "", answer_id: answerId },
        });
        writes.splice(0);
      }
      button("Retry")?.click();
      if (changed) {
        await waitFor(() => expect(document.body.textContent).toContain("The question changed"));
        expect(document.body.textContent).toContain("Approve the new plan?");
        expect(button("Approve")?.disabled).toBe(false);
        expect(conflicts).toEqual([{ collection: "tasks", id: "t1" }]);
        expect(writes).toHaveLength(1);
        expect(writes[0].value).not.toHaveProperty("response");
        expect((await collection("tasks").get("t1"))?.value).not.toHaveProperty("response");
        button("Approve")?.click();
        await waitFor(() => expect(requests).toHaveLength(2));
        expect(requests[1].params).toMatchObject({
          task_id: "t1",
          decision: "approve",
          asked_at: secondAskedAt,
        });
      } else if (state === "completed") {
        await waitFor(() => expect(document.body.textContent).toContain("Finished"));
        expect(document.body.textContent).not.toContain("The question changed");
        expect(writes).toHaveLength(0);
      } else {
        await waitFor(() => expect(writes).toHaveLength(1));
        expect(writes[0]).toMatchObject({
          collection: "tasks",
          id: "t1",
          value: {
            response: {
              decision: "approve",
              answer_id: (requests[0].params as { answer_id: string }).answer_id,
            },
          },
        });
      }
      expect(requests).toHaveLength(changed ? 2 : 1);
      expect(requests[0].params).toMatchObject({ asked_at: firstAskedAt });
    },
  );

  it("keeps the first response when a conflicting answer is accepted", async () => {
    let injected = false;
    const firstResponse = { decision: "reject", text: "No", answer_id: "first-answer" };
    const { load, requests, writes, conflicts, ready } = startClimber({
      replaceHook: async (name, id, value, replace, options) => {
        if (!injected && name === "tasks" && (value as { response?: unknown }).response) {
          injected = true;
          await replace(id, {
            ...WAITING_TASK,
            asked_at: "2026-11-01T10:00:00Z",
            response: firstResponse,
          });
        }
        return replace(id, value, options);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: CLIMBING },
      tasks: { t1: { ...WAITING_TASK, asked_at: "2026-11-01T10:00:00Z" } },
    });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Someone already answered this"),
    );
    expect(requests).toHaveLength(1);
    const second = requests[0].params as { answer_id: string };
    expect(second.answer_id).toBeTruthy();
    expect(second.answer_id).not.toBe(firstResponse.answer_id);
    expect(conflicts).toEqual([{ collection: "tasks", id: "t1" }]);
    expect(writes).toHaveLength(1);
    expect(writes[0]).toMatchObject({ value: { response: firstResponse } });
    expect(document.body.textContent).not.toContain("You approved");
    expect(document.body.textContent).toContain("You rejected: No");
  });

  it.each([
    { name: "matching", response: { decision: "approve", text: "" }, notice: false },
    { name: "different", response: { decision: "reject", text: "No" }, notice: true },
  ])("handles a $name legacy response without overwriting it", async ({ response, notice }) => {
    const { load, collection, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    await collection("tasks").replace("t1", { ...WAITING_TASK, response });
    writes.splice(0);
    button("Approve")?.click();
    await waitFor(() =>
      expect(document.querySelector('section[aria-label="Waiting on you"]')).toBeNull(),
    );
    expect(writes).toHaveLength(0);
    expect(requests).toHaveLength(1);
    expect(document.body.textContent?.includes("Someone already answered this")).toBe(notice);
    expect((await collection("tasks").get("t1"))?.value).toMatchObject({ response });
  });

  it("retains the accepted answer when unrelated task metadata changes", async () => {
    let armConflict = false;
    let injected = false;
    const { load, writes, failing, conflicts, ready } = startClimber({
      replaceHook: async (name, id, value, replace, options) => {
        if (
          armConflict &&
          !injected &&
          name === "tasks" &&
          (value as { response?: unknown }).response
        ) {
          injected = true;
          await replace(id, {
            ...WAITING_TASK,
            asked_at: "2026-11-01T10:00:00Z",
            updated_at: "2026-11-01T11:00:00Z",
            result: "A status update",
          });
        }
        return replace(id, value, options);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: CLIMBING },
      tasks: { t1: { ...WAITING_TASK, asked_at: "2026-11-01T10:00:00Z" } },
    });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    failing.tasks = 1;
    button("Approve")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    armConflict = true;
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(conflicts).toEqual([{ collection: "tasks", id: "t1" }]);
    expect(writes[1]).toMatchObject({
      value: { response: { decision: "approve" }, result: "A status update" },
    });
  });

  it("keeps an oversized multibyte answer and sends one at the byte budget", async () => {
    const { load, requests, writes, ready } = startClimber();
    const task = { ...WAITING_TASK, status: "needs_input" };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: task } });
    await waitFor(() => expect(button("Send answer")).toBeDefined());

    const params = {
      task_id: "t1",
      decision: "answer",
      text: "",
      asked_at: "",
      answer_id: "answer-" + "0".repeat(32),
      question: "0".repeat(64),
    };
    const budget = 8192 - 128;
    const room = budget - jsonBytes(params);
    const under = "🙂".repeat(Math.floor(room / 4)) + "x".repeat(room % 4);
    const over = under + "x";
    typeInto("#resp-t1", over);
    button("Send answer")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("This is too long to send (1 byte over)"),
    );
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).value).toBe(over);

    typeInto("#resp-t1", under);
    button("Send answer")?.click();
    await waitFor(() => expect(requests).toHaveLength(1));
    expect((requests[0].params as { text: string }).text).toBe(under);
    expect(jsonBytes(requests[0].params)).toBe(budget);
  });

  it.each([
    { stage: "new", label: "Evaluate feasibility", selector: "#ctx-eval" },
    { stage: "not_feasible", label: "Re-evaluate", selector: "#ctx-reeval" },
    { stage: "planned", label: "Revise plan with feedback", selector: "#fb-plan" },
    { stage: "planned", label: "Go: start climbing", selector: "#fb-plan" },
  ])("does not send an oversized $label draft", async ({ stage, label, selector }) => {
    const { load, requests, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, stage } } });
    await waitFor(() => expect(button(label)).toBeDefined());
    const draft = "🙂".repeat(2100);
    typeInto(selector, draft);
    button(label)?.click();
    await waitFor(() => expect(document.body.textContent).toContain("This is too long to send"));
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector(selector) as HTMLTextAreaElement).value).toBe(draft);
  });

  it("rejects feedback above its character schema limit before requesting", async () => {
    const { load, requests, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Revise plan with feedback")).toBeDefined());
    typeInto("#fb-plan", "a".repeat(4001));
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("This is too long to send"));
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#fb-plan") as HTMLTextAreaElement).value).toHaveLength(4001);
  });

  it("counts JSON escaping when checking the serialized feedback size", async () => {
    const { load, requests, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Revise plan with feedback")).toBeDefined());
    const feedback = '"'.repeat(4000);
    typeInto("#fb-plan", feedback);
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("This is too long to send"));
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#fb-plan") as HTMLTextAreaElement).value).toBe(feedback);
  });

  it("checks the scan hint's character schema before sending", async () => {
    const { load, requests, writes, ready } = startClimber();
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

  it("sends the SHA-256 digest of the exact legacy question content", async () => {
    const { load, requests, ready } = startClimber();
    const task = {
      ...WAITING_TASK,
      ask: "Approve **café**?",
      detail: "🙂 detail",
      options: ["yes", "no"],
    };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: task } });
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

  it.each([0, 1, 31, 55, 56, 64, 127, 4000])(
    "hashes a multibyte question of length %i",
    async (length) => {
      const { load, requests, ready } = startClimber();
      const task = {
        ...WAITING_TASK,
        ask: "é".repeat(length),
        detail: "🙂",
        options: ["yes", "no"],
      };
      await waitFor(() => expect(ready()).toBe(true));
      await load({ climbs: { c1: CLIMBING }, tasks: { t1: task } });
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
      expect((requests[0].params as { question: string }).question).toBe(
        createHash("sha256").update(question, "utf8").digest("hex"),
      );
    },
  );

  it("interlocks conflicting task answers until an uncertain approval is retried", async () => {
    const options: ({ idempotencyKey?: string } | undefined)[] = [];
    const { load, writes, requests, ready } = startClimber({
      request: (_action, option) => {
        options.push(option);
        return options.length === 1
          ? Promise.reject(
              Object.assign(new Error("request timed out"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "answer-op",
              }),
            )
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: CLIMBING },
      tasks: {
        t1: { ...WAITING_TASK, asked_at: "2026-11-01T10:00:00Z" },
        t2: { ...WAITING_TASK, title: "Another task" },
      },
    });
    await waitFor(() => expect(byId("approve-t1")).not.toBeNull());
    typeInto("#resp-t1", "Proceed");
    byId("approve-t1").click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const task = byId("needs-t1");
    const reject = [...task.querySelectorAll("button")].find(
      (item) => item.textContent === "Reject",
    );
    expect(reject?.disabled).toBe(true);
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).disabled).toBe(true);
    expect((byId("approve-t2") as HTMLButtonElement).disabled).toBe(false);
    reject?.click();
    expect(requests).toHaveLength(1);
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(options).toEqual([undefined, { idempotencyKey: "answer-op" }]);
    expect(requests).toHaveLength(2);
    expect((requests[0].params as { question: string }).question).toBe(
      (requests[1].params as { question: string }).question,
    );
    const answerId = (requests[0].params as { answer_id: string }).answer_id;
    expect(answerId).toBeTruthy();
    expect(requests.map((entry) => entry.params)).toEqual([
      {
        task_id: "t1",
        decision: "approve",
        text: "Proceed",
        asked_at: "2026-11-01T10:00:00Z",
        answer_id: answerId,
        question: expect.stringMatching(/^[a-f0-9]{64}$/),
      },
      {
        task_id: "t1",
        decision: "approve",
        text: "Proceed",
        asked_at: "2026-11-01T10:00:00Z",
        answer_id: answerId,
        question: expect.stringMatching(/^[a-f0-9]{64}$/),
      },
    ]);
    expect(writes[0]).toMatchObject({
      collection: "tasks",
      id: "t1",
      value: { response: { decision: "approve", text: "Proceed" } },
    });
    await waitFor(() => expect(document.getElementById("needs-t1")).toBeNull());
    expect(document.body.textContent).toContain("You approved: Proceed");
  });

  it("lets the new question be answered while the old receipt is still pending", async () => {
    let acceptOld: ((receipt: { actionId: string }) => void) | undefined;
    const { load, listeners, collection, requests, writes, actionWatches, ready } = startClimber({
      request: () =>
        requests.length === 1
          ? new Promise((resolve) => {
              acceptOld = resolve;
            })
          : Promise.resolve({ actionId: "a2" }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    typeInto("#resp-t1", "Old question note");
    button("Approve")?.click();
    const newer = await collection("tasks").replace("t1", {
      ...WAITING_TASK,
      ask: "Approve question B?",
    });
    writes.splice(0);
    listeners.tasks?.({ status: "live", items: [newer], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Approve question B?"));
    expect(button("Reject")?.disabled).toBe(false);
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).value).toBe("");
    typeInto("#resp-t1", "New question note");
    button("Reject")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      value: {
        ask: "Approve question B?",
        response: { decision: "reject", text: "New question note" },
      },
    });
    acceptOld?.({ actionId: "a1" });
    await waitFor(() =>
      expect(actionWatches.some((watch) => watch.options.actionIds?.includes("a1"))).toBe(true),
    );
    expect(requests).toHaveLength(2);
    expect(writes).toHaveLength(1);
  });

  it("does not let a stale save failure replace the new question's retry", async () => {
    let rejectOld: ((error: Error) => void) | undefined;
    let answerWrites = 0;
    const { load, listeners, collection, writes, ready } = startClimber({
      replaceHook: (name, id, value, replace, options) => {
        if (name !== "tasks" || !(value as { response?: unknown }).response)
          return replace(id, value, options);
        answerWrites += 1;
        if (answerWrites === 1)
          return new Promise((_resolve, reject) => {
            rejectOld = reject;
          });
        if (answerWrites === 2) return Promise.reject(new Error("new answer write failed"));
        return replace(id, value, options);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() => expect(rejectOld).toBeDefined());
    const newer = await collection("tasks").replace("t1", {
      ...WAITING_TASK,
      ask: "Approve question B?",
    });
    writes.splice(0);
    listeners.tasks?.({ status: "live", items: [newer], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Approve question B?"));
    button("Reject")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("new answer write failed"));
    rejectOld?.(new Error("old answer write failed"));
    await new Promise((resolve) => {
      setTimeout(resolve, 40);
    });
    expect(document.body.textContent).toContain("new answer write failed");
    expect(document.body.textContent).not.toContain("old answer write failed");
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      value: { ask: "Approve question B?", response: { decision: "reject" } },
    });
  });

  it("trims a saved multibyte task answer while sending it in full", async () => {
    const { load, requests, writes, ready } = startClimber();
    const task = {
      ...WAITING_TASK,
      status: "needs_input",
      ask: "a".repeat(4000),
      detail: "😀".repeat(3900),
    };
    const answer = "🙂".repeat(1900);
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: task } });
    await waitFor(() => expect(document.querySelector("#resp-t1")).not.toBeNull());
    typeInto("#resp-t1", answer);
    button("Send answer")?.click();
    expect(requests[0]).toMatchObject({ params: { text: answer }, writesBefore: 0 });
    await waitFor(() => expect(writes).toHaveLength(1));
    const saved = writes[0].value as { response: { text: string } };
    expect(jsonBytes(saved)).toBeLessThanOrEqual(26624);
    expect(saved.response.text.length).toBeGreaterThan(0);
    expect(saved.response.text.length).toBeLessThan(answer.length);
    expect(answer.startsWith(saved.response.text)).toBe(true);
    await waitFor(() => expect(document.body.textContent).toContain("saved copy was shortened"));
  });

  it("does not resend an answer after the task finishes", async () => {
    let attempt = 0;
    const { load, listeners, requests, ready } = startClimber({
      request: () => {
        attempt += 1;
        return attempt === 1
          ? Promise.reject(
              Object.assign(new Error("offline"), {
                code: "UNAVAILABLE",
                operationId: "answer-op",
              }),
            )
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    listeners.tasks?.({
      status: "live",
      items: [{ id: "t1", version: "v2", value: { ...WAITING_TASK, status: "done" } }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.getElementById("needs-t1")).toBeNull());
    expect(button("Retry")).toBeUndefined();
    expect(requests).toHaveLength(1);
  });

  it("distinguishes an identical question asked again with a new timestamp", async () => {
    const { load, listeners, collection, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "old-op" }),
        ),
    });
    const question = { ...WAITING_TASK, status: "blocked", asked_at: "2026-11-01T10:00:00Z" };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: question } });
    await waitFor(() => expect(document.querySelector("#resp-t1")).not.toBeNull());
    typeInto("#resp-t1", "Old answer");
    button("Send answer")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const newer = await collection("tasks").replace("t1", {
      ...question,
      asked_at: "2026-11-01T11:00:00Z",
    });
    listeners.tasks?.({ status: "live", items: [newer], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("The question changed"));
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).value).toBe("");
    expect(button("Send answer")?.disabled).toBe(false);
    expect(button("Retry")).toBeUndefined();
  });

  it("unlocks a changed blocked question after an uncertain answer", async () => {
    const { load, listeners, collection, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "old-op" }),
        ),
    });
    const blocked = {
      climb_id: "c1",
      title: "Blocked work",
      status: "blocked",
      detail: "Old reason",
      options: ["Old option"],
    };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: blocked } });
    await waitFor(() => expect(button("Old option")).toBeDefined());
    button("Old option")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const newer = await collection("tasks").replace("t1", {
      ...blocked,
      detail: "New reason",
      options: ["New option"],
    });
    listeners.tasks?.({ status: "live", items: [newer], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("New reason"));
    expect(button("New option")?.disabled).toBe(false);
    expect(document.body.textContent).toContain("The question changed");
  });

  it("unlocks task answer controls after a definite gesture refusal", async () => {
    const { load, ready } = startClimber({ refuseRequests: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("That needs a fresh click"));
    expect(button("Reject")?.disabled).toBe(false);
  });

  it("offers a blocked task's options and free text to unblock it, and sends the answer", async () => {
    const htmlOverride = HILL_CLIMBER_HTML.replace(
      "(async () => {",
      "window.scrollTo = function () { document.body.dataset.unblockScrolls = String(Number(document.body.dataset.unblockScrolls || 0) + 1); }; (async () => {",
    );
    const { load, requests, writes, ready } = startClimber({ htmlOverride });
    const blocked = {
      ...WAITING_TASK,
      title: "Choose a path",
      status: "blocked",
      ask: "Pick **a path**",
      options: ["Use default", "Skip"],
    };
    const input = { ...WAITING_TASK, title: "Input first", status: "needs_input", ask: "Which?" };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: blocked, t2: input, t3: WAITING_TASK } });
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (3)"));
    expect(byId("needs-top").textContent).toContain("3 waiting on you");
    expect([...document.querySelectorAll(".needs-item")].map((item) => item.id)).toEqual([
      "needs-t3",
      "needs-t2",
      "needs-t1",
    ]);
    const panelTask = byId("needs-t1");
    expect(panelTask.textContent).toContain("Blocked");
    expect(panelTask.querySelector("strong")?.textContent).toBe("a path");
    expect(panelTask.querySelector("#resp-t1")).not.toBeNull();
    const blockedLabel = [...document.querySelectorAll("button.badge-button")].find((item) =>
      item.textContent?.includes("Blocked ↑"),
    ) as HTMLButtonElement;
    const previousScrolls = Number(document.body.dataset.unblockScrolls || 0);
    blockedLabel.click();
    expect(document.activeElement?.id).toBe("opt-t1-0");
    expect(Number(document.body.dataset.unblockScrolls)).toBe(previousScrolls + 1);
    button("Unblock")?.click();
    expect(document.activeElement?.id).toBe("opt-t1-0");
    expect(Number(document.body.dataset.unblockScrolls)).toBe(previousScrolls + 2);
    button("Use default")?.click();
    expect(requests).toEqual([
      {
        action: "respond_to_task",
        params: {
          task_id: "t1",
          decision: "answer",
          text: "Use default",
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
      value: { response: { decision: "answer", text: "Use default" } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (2)"));
    expect(document.body.textContent).toContain("You answered: Use default");
    const tasksCard = [...document.querySelectorAll(".card")].find(
      (card) => card.querySelector("h3")?.textContent === "Tasks",
    );
    expect(tasksCard?.textContent).toContain("1 answered");
    expect(tasksCard?.textContent).not.toContain("1 blocked");
  });

  it("uses blocked task detail as the prompt and sends a free-text unblock answer", async () => {
    const { load, requests, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: CLIMBING },
      tasks: {
        t1: {
          climb_id: "c1",
          title: "Blocked work",
          status: "blocked",
          detail: "Waiting on **review**",
        },
      },
    });
    await waitFor(() => expect(byId("needs-t1")).not.toBeNull());
    expect(byId("needs-t1").querySelector("strong")?.textContent).toBe("review");
    expect(byId("needs-t1").querySelector("details")).toBeNull();
    const label = [...document.querySelectorAll("button.badge-button")].find((item) =>
      item.textContent?.includes("Blocked ↑"),
    ) as HTMLButtonElement;
    label.click();
    expect(document.activeElement?.id).toBe("resp-t1");
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).placeholder).toBe(
      "Tell the agent how to unblock this",
    );
    typeInto("#resp-t1", "I will nudge the reviewer");
    button("Send answer")?.click();
    expect(requests).toEqual([
      {
        action: "respond_to_task",
        params: {
          task_id: "t1",
          decision: "answer",
          text: "I will nudge the reviewer",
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
      value: { response: { decision: "answer", text: "I will nudge the reviewer" } },
    });
  });

  it.each(["needs_input", "blocked"])(
    "keeps %s choices interlocked after an uncertain answer and retries the same operation",
    async (status) => {
      const options: ({ idempotencyKey?: string } | undefined)[] = [];
      const { load, requests, writes, ready } = startClimber({
        request: (_action, option) => {
          options.push(option);
          return options.length === 1
            ? Promise.reject(
                Object.assign(new Error("timeout"), {
                  code: "DEADLINE_EXCEEDED",
                  operationId: "blocked-op",
                }),
              )
            : Promise.resolve({ actionId: "a1" });
        },
      });
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        climbs: { c1: CLIMBING },
        tasks: { t1: { ...WAITING_TASK, status, options: ["Try another path", "Skip"] } },
      });
      await waitFor(() => expect(button("Try another path")).toBeDefined());
      button("Try another path")?.click();
      await waitFor(() => expect(button("Retry")).toBeDefined());
      expect(button("Skip")?.disabled).toBe(true);
      expect(button("Send answer")?.disabled).toBe(true);
      expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).disabled).toBe(true);
      button("Retry")?.click();
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(options).toEqual([undefined, { idempotencyKey: "blocked-op" }]);
      expect((requests[0].params as { question: string }).question).toBe(
        (requests[1].params as { question: string }).question,
      );
      const answerId = (requests[0].params as { answer_id: string }).answer_id;
      expect(answerId).toBeTruthy();
      expect(requests.map((r) => r.params)).toEqual([
        {
          task_id: "t1",
          decision: "answer",
          text: "Try another path",
          asked_at: "",
          answer_id: answerId,
          question: expect.stringMatching(/^[a-f0-9]{64}$/),
        },
        {
          task_id: "t1",
          decision: "answer",
          text: "Try another path",
          asked_at: "",
          answer_id: answerId,
          question: expect.stringMatching(/^[a-f0-9]{64}$/),
        },
      ]);
      expect(writes[0]).toMatchObject({
        id: "t1",
        value: { response: { decision: "answer", text: "Try another path", answer_id: answerId } },
      });
    },
  );

  it("retries saving a blocked answer before the climb starts without resending it", async () => {
    const { load, requests, writes, failing, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: PLANNED },
      tasks: { t1: { ...WAITING_TASK, status: "blocked", options: ["Wait"] } },
    });
    await waitFor(() => expect(button("Wait")).toBeDefined());
    expect(document.body.textContent).toContain("Waiting on you (1)");
    expect(byId("needs-top").textContent).toContain("2 waiting on you");
    failing.tasks = 1;
    button("Wait")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(requests).toHaveLength(1);
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "tasks",
      id: "t1",
      value: { response: { decision: "answer", text: "Wait" } },
    });
    expect(requests).toHaveLength(1);
    const action = HILL_CLIMBER_REVISION.actions?.find(
      (item) => item.name === "respond_to_task",
    )?.description;
    expect(action).toMatch(
      /no `owner_session_id`[^.]*receiving space session handles this answer itself/,
    );
    expect(action).toMatch(/no owner or loop is required/i);
  });

  it("offers Resume for a copied running climb but not one owned by this space", async () => {
    const { load, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...CLIMBING, owner_space_id: "original-space" } } });
    await waitFor(() => expect(button("Resume")).toBeDefined());
    expect(button("Resume")?.disabled).toBe(false);
    expect(document.body.textContent).toContain(
      "Copied from another space. Resume continues the climb here.",
    );
    button("Resume")?.click();
    expect(requests).toMatchObject([{ action: "control_climb", params: { command: "resume" } }]);
  });

  it.each([
    { stage: "paused", label: "Resume" },
    { stage: "done", label: "Climb further" },
  ])("offers $label for a copied $stage climb", async ({ stage, label }) => {
    const { load, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...CLIMBING, stage, owner_space_id: "original-space" } } });
    await waitFor(() => expect(button(label)).toBeDefined());
    expect(button(label)?.disabled).toBe(false);
    expect(document.body.textContent).toContain("Copied from another space");
    button(label)?.click();
    expect(requests).toMatchObject([{ action: "control_climb", params: { command: "resume" } }]);
  });

  it("does not show copy adoption controls for the same space", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...CLIMBING, owner_space_id: "app1" } } });
    await waitFor(() => expect(button("Pause")).toBeDefined());
    expect(button("Resume")).toBeUndefined();
    expect(document.body.textContent).not.toContain("Copied from another space");
  });

  it("does not ask again for a blocked task with a recorded response", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: CLIMBING },
      tasks: {
        t1: { ...WAITING_TASK, status: "blocked", response: { decision: "answer", text: "Wait" } },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("You answered: Wait"));
    expect(document.querySelector('section[aria-label="Waiting on you"]')).toBeNull();
    expect(button("Unblock")).toBeUndefined();
  });

  it("answers a task waiting on the person, then records the answer on the task", async () => {
    const { load, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });

    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(document.body.textContent).toContain("Deploy branch fast-tests to staging?");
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

  it("takes the person from a waiting task in the task list to its options", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });

    await waitFor(() => expect(document.querySelector("button.badge-button")).not.toBeNull());
    const label = document.querySelector("button.badge-button") as HTMLButtonElement;
    expect(label.textContent).toBe("Needs approval ↑");
    label.click();
    expect(byId("needs-t1").classList.contains("flash")).toBe(true);
    expect(document.activeElement?.id).toBe("approve-t1");

    byId("needs-t1").classList.remove("flash");
    (document.activeElement as HTMLElement).blur();
    button("Review and approve")?.click();
    expect(byId("needs-t1").classList.contains("flash")).toBe(true);
    expect(document.activeElement?.id).toBe("approve-t1");
  });

  it("draws the climb's best, latest and target, and its runs as a table", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, series: { s1: PRIMARY_SERIES } });

    await waitFor(() => expect(document.querySelector(".tiles")).not.toBeNull());
    const tiles = document.querySelector(".tiles")?.textContent ?? "";
    expect(tiles).toContain("Best Wall time11.5 min");
    expect(tiles).toContain("Latest run12.1 min");
    expect(tiles).toContain("Target8 min");
    expect(document.querySelector("[data-chart='s1'] svg path")).not.toBeNull();

    button("Table")?.click();
    await waitFor(() => expect(document.querySelectorAll("table.data tbody tr")).toHaveLength(3));
  });

  it("renders near-equal and constant series without freezing", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: { ...CLIMBING, metric: { name: "Metric", direction: "lower" } } },
      series: {
        near: {
          climb_id: "c1",
          name: "Near",
          direction: "lower",
          role: "primary",
          points: [{ value: 1 }, { value: 1.0000000000000002 }],
        },
        constant: {
          climb_id: "c1",
          name: "Constant",
          role: "guardrail",
          points: [{ value: 1 }, { value: 1 }],
        },
        extreme: {
          climb_id: "c1",
          name: "Extreme",
          role: "guardrail",
          points: [{ value: -1e308 }, { value: 1e308 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelectorAll("[data-chart] svg")).toHaveLength(3));
    for (const chart of document.querySelectorAll("[data-chart] svg")) {
      expect(chart.innerHTML).not.toMatch(/NaN|Infinity/);
    }
  });

  it("cannot discard while Go is awaiting acceptance, even with confirmation open", async () => {
    let accept: ((value: { actionId: string }) => void) | undefined;
    const { load, deletions, ready } = startClimber({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Go: start climbing")?.click();
    await waitFor(() => expect(button("Discard")?.disabled).toBe(true));
    button("Discard")?.click();
    expect(deletions).toEqual([]);
    accept?.({ actionId: "a1" });
  });

  it("keeps discard blocked after an uncertain Go request until the same operation resolves", async () => {
    const options: ({ idempotencyKey?: string } | undefined)[] = [];
    const { load, deletions, requests, finishActions, ready } = startClimber({
      request: (_action, option) => {
        options.push(option);
        if (options.length === 1) {
          return Promise.reject(
            Object.assign(new Error("request timed out"), {
              code: "DEADLINE_EXCEEDED",
              operationId: "op1",
            }),
          );
        }
        if (options.length === 2) return Promise.reject(gateRefusal());
        return Promise.resolve({ actionId: "a3" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Go: start climbing")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(button("Discard")?.disabled).toBe(true);
    button("Discard")?.click();
    expect(deletions).toEqual([]);
    button("Retry")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(button("Discard")?.disabled).toBe(true);
    button("Retry")?.click();
    await waitFor(() => expect(requests).toHaveLength(3));
    expect(options).toEqual([undefined, { idempotencyKey: "op1" }, { idempotencyKey: "op1" }]);
    await waitFor(() => expect(button("Discard")?.disabled).toBe(true));
    finishActions();
    await waitFor(() => expect(button("Discard")?.disabled).toBe(false));
  });

  it("keeps an uncertain request retry visible after the climb changes stage", async () => {
    let attempt = 0;
    const { load, listeners, requests, ready } = startClimber({
      request: () => {
        attempt += 1;
        return attempt === 1
          ? Promise.reject(
              Object.assign(new Error("offline"), { code: "UNAVAILABLE", operationId: "op1" }),
            )
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    button("Go: start climbing")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    listeners.climbs?.({
      status: "live",
      items: [{ id: "c1", version: "v2", value: { ...PLANNED, stage: "evaluating" } }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("The agent is evaluating"));
    expect(button("Retry")?.disabled).toBe(true);
    expect(document.body.textContent).toContain("The climb has moved past this step.");
    button("Retry")?.click();
    expect(requests).toHaveLength(1);
    listeners.climbs?.({
      status: "live",
      items: [{ id: "c1", version: "v3", value: PLANNED }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(button("Retry")?.disabled).toBe(false));
    button("Retry")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
  });

  it("recovers an uncertain evaluation receipt after the plan is ready", async () => {
    const options: ({ idempotencyKey?: string } | undefined)[] = [];
    const { load, listeners, requests, finishActions, ready } = startClimber({
      request: (_action, option) => {
        options.push(option);
        return options.length === 1
          ? Promise.reject(
              Object.assign(new Error("timeout"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "eval-op",
              }),
            )
          : Promise.resolve({ actionId: "a2" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, stage: "new" } } });
    await waitFor(() => expect(button("Evaluate feasibility")).toBeDefined());
    button("Evaluate feasibility")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    listeners.climbs?.({
      status: "live",
      items: [{ id: "c1", version: "v2", value: PLANNED }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    expect(button("Go: start climbing")?.disabled).toBe(true);
    expect(button("Retry")?.disabled).toBe(false);
    button("Retry")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(options).toEqual([undefined, { idempotencyKey: "eval-op" }]);
    expect((requests[1].params as { request_id: string }).request_id).toBe(
      (requests[0].params as { request_id: string }).request_id,
    );
    finishActions();
    await waitFor(() => expect(button("Go: start climbing")?.disabled).toBe(false));
  });

  it("does not recover an evaluation against a different target", async () => {
    const { load, listeners, requests, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), {
            code: "DEADLINE_EXCEEDED",
            operationId: "eval-op",
          }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, stage: "new" } } });
    await waitFor(() => expect(button("Evaluate feasibility")).toBeDefined());
    button("Evaluate feasibility")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    listeners.climbs?.({
      status: "live",
      items: [{ id: "c2", version: "v2", value: PLANNED }],
      nextCursor: null,
    } as never);
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "An earlier request belonged to a different target or plan",
      ),
    );
    expect(button("Retry")).toBeUndefined();
    expect(requests).toHaveLength(1);
  });

  it("reconciles a lost revision receipt from matching terminal progress after the plan changes", async () => {
    const { load, listeners, requests, writes, actionWatches, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "rev-op" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Feedback for revision 1");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    listeners.climbs?.({
      status: "live",
      items: [
        { id: "c1", version: "v2", value: { ...PLANNED, plan: { ...PLANNED.plan, revision: 2 } } },
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    expect(button("Go: start climbing")?.disabled).toBe(true);
    const watch = actionWatches.find((entry) => !entry.options.actionIds && !entry.disposed)!;
    const emit = (params: unknown, requestedAt: string, status = "done") =>
      watch.listener({
        status: "live",
        items: [{ id: "rev-result", action: "revise_plan", params, status, requestedAt }],
      });
    const original = requests[0].params as { feedback: string; request_id: string };
    const future = new Date(Date.now() + 1000).toISOString();
    emit({ ...original, feedback: "unrelated" }, future);
    expect(button("Go: start climbing")?.disabled).toBe(true);
    emit({ ...original, request_id: "another-request" }, future);
    expect(button("Go: start climbing")?.disabled).toBe(true);
    emit({ feedback: original.feedback }, future);
    expect(button("Go: start climbing")?.disabled).toBe(true);
    emit(original, "", "running");
    expect(button("Go: start climbing")?.disabled).toBe(true);
    emit(original, "", "not_found");
    expect(button("Go: start climbing")?.disabled).toBe(true);
    emit(original, "");
    await waitFor(() => expect(button("Go: start climbing")?.disabled).toBe(false));
    expect(original.request_id).toBeTruthy();
    expect(button("Revise plan with feedback")?.disabled).toBe(false);
    expect(button("Pick a different target")?.disabled).toBe(false);
    expect(writes).toHaveLength(0);
    expect(requests).toHaveLength(1);
  });

  it("does not reconcile matching terminal progress against a different target", async () => {
    const { load, listeners, requests, actionWatches, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "rev-op" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Same feedback");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    listeners.climbs?.({
      status: "live",
      items: [{ id: "c2", version: "v2", value: PLANNED }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("different target or plan"));
    const watch = actionWatches.find((entry) => !entry.options.actionIds && !entry.disposed)!;
    watch.listener({
      status: "live",
      items: [
        {
          id: "other",
          action: "revise_plan",
          params: requests[0].params,
          status: "done",
          requestedAt: new Date(Date.now() + 1000).toISOString(),
        },
      ],
    });
    expect(button("Go: start climbing")?.disabled).toBe(true);
  });

  it("uses post-request terminal progress only for an ID-less legacy operation", async () => {
    const htmlOverride = HILL_CLIMBER_HTML.replace(
      'if (preStart && !retrying) params = Object.assign({}, params, { request_id: randomId("request") });',
      "",
    );
    expect(htmlOverride).not.toBe(HILL_CLIMBER_HTML);
    const { load, listeners, requests, actionWatches, ready } = startClimber({
      htmlOverride,
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), {
            code: "DEADLINE_EXCEEDED",
            operationId: "legacy-op",
          }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Legacy feedback");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(requests[0].params).toEqual({
      feedback: "Legacy feedback",
      climb_id: "c1",
      plan_revision: 1,
    });
    listeners.climbs?.({
      status: "live",
      items: [
        { id: "c1", version: "v2", value: { ...PLANNED, plan: { ...PLANNED.plan, revision: 2 } } },
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    const watch = actionWatches.find((entry) => !entry.options.actionIds && !entry.disposed)!;
    const emit = (id: string, params: unknown, requestedAt: string) =>
      watch.listener({
        status: "live",
        items: [{ id, action: "revise_plan", params, status: "done", requestedAt }],
      });
    emit("old", requests[0].params, "2020-01-01T00:00:00Z");
    emit(
      "new-format",
      { feedback: "Legacy feedback", request_id: "another" },
      new Date(Date.now() + 1000).toISOString(),
    );
    expect(button("Go: start climbing")?.disabled).toBe(true);
    emit("legacy", requests[0].params, new Date(Date.now() + 1000).toISOString());
    await waitFor(() => expect(button("Go: start climbing")?.disabled).toBe(false));
  });

  it("does not save old feedback if a revision changes while its recovery receipt is pending", async () => {
    let resolveRetry: ((receipt: { actionId: string }) => void) | undefined;
    let calls = 0;
    const { load, listeners, writes, requests, ready } = startClimber({
      request: () => {
        calls += 1;
        return calls === 1
          ? Promise.reject(
              Object.assign(new Error("timeout"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "rev-op",
              }),
            )
          : new Promise((resolve) => {
              resolveRetry = resolve;
            });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Old feedback");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(resolveRetry).toBeDefined());
    listeners.climbs?.({
      status: "live",
      items: [
        { id: "c1", version: "v2", value: { ...PLANNED, plan: { ...PLANNED.plan, revision: 2 } } },
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    resolveRetry?.({ actionId: "a2" });
    await waitFor(() => expect(document.body.textContent).toContain("Revising the plan"));
    expect(requests).toHaveLength(2);
    expect(requests[0].params).toMatchObject({
      feedback: "Old feedback",
      climb_id: "c1",
      plan_revision: 1,
      request_id: expect.any(String),
    });
    expect(requests[1].params).toEqual(requests[0].params);
    expect(writes).toHaveLength(0);
  });

  it("does not retry a refused revision while Go is pending or the climb is running", async () => {
    let accept: ((value: { actionId: string }) => void) | undefined;
    const { load, listeners, requests, writes, ready } = startClimber({
      request: (action) =>
        action === "revise_plan"
          ? Promise.reject(gateRefusal())
          : new Promise((resolve) => {
              accept = resolve;
            }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Change the plan");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Go: start climbing")?.click();
    await waitFor(() => expect(button("Retry")?.disabled).toBe(true));
    button("Retry")?.click();
    expect(requests.map((r) => r.action)).toEqual(["revise_plan", "start_climb"]);
    accept?.({ actionId: "a2" });
    await waitFor(() => expect(writes).toHaveLength(1));
    listeners.climbs?.({
      status: "live",
      items: [{ id: "c1", version: "v2", value: CLIMBING }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(button("Pause")).toBeDefined());
    expect(button("Retry")?.disabled).toBe(true);
    button("Retry")?.click();
    expect(requests.map((r) => r.action)).toEqual(["revise_plan", "start_climb"]);
  });

  it("removes a refused revision retry when its target is discarded and replaced", async () => {
    const { load, listeners, requests, writes, finishActions, ready } = startClimber({
      request: (action) =>
        action === "revise_plan"
          ? Promise.reject(gateRefusal())
          : Promise.resolve({ actionId: "a2" }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Feedback for target A");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const staleRetry = button("Retry");
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(document.querySelector("#own-title")).not.toBeNull());
    typeInto("#own-title", "Target B");
    button("Climb this target")?.click();
    await waitFor(() =>
      expect(requests.map((request) => request.action)).toEqual(["revise_plan", "evaluate_climb"]),
    );
    finishActions();
    listeners.climbs?.({
      status: "live",
      items: [
        {
          id: writes.find((write) => write.collection === "climbs")!.id,
          version: "v9",
          value: { ...PLANNED, title: "Target B" },
        },
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Target B"));
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    expect(button("Retry")).toBeUndefined();
    staleRetry?.click();
    expect(requests.map((request) => request.action)).toEqual(["revise_plan", "evaluate_climb"]);
  });

  it("invalidates a refused retry when the displayed plan revision changes", async () => {
    const { load, listeners, requests, ready } = startClimber({ refuseRequests: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Feedback for revision 1");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const staleRetry = button("Retry");
    listeners.climbs?.({
      status: "live",
      items: [
        { id: "c1", version: "v2", value: { ...PLANNED, plan: { ...PLANNED.plan, revision: 2 } } },
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    expect(button("Retry")).toBeUndefined();
    staleRetry?.click();
    expect(requests).toHaveLength(1);
  });

  it("does not send feedback from a stale plan control", async () => {
    const { load, listeners, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Feedback for revision 1");
    const staleControl = button("Revise plan with feedback");
    listeners.climbs?.({
      status: "live",
      items: [
        { id: "c1", version: "v2", value: { ...PLANNED, plan: { ...PLANNED.plan, revision: 2 } } },
      ],
      nextCursor: null,
    } as never);
    staleControl?.click();
    expect(requests).toHaveLength(0);
    await waitFor(() => expect(document.body.textContent).toContain("The target or plan changed"));
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    typeInto("#fb-plan", "Feedback for revision 2");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].params).toMatchObject({
      feedback: "Feedback for revision 2",
      climb_id: "c1",
      plan_revision: 2,
    });
  });

  it("binds feedback to the displayed plan when another tab finishes a revision first", async () => {
    const { load, requests, actionWatches, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    const watch = actionWatches.find((entry) => !entry.options.actionIds && !entry.disposed)!;
    watch.listener({
      status: "live",
      items: [{ id: "other-tab", action: "revise_plan", status: "running", params: {} }],
    });
    await waitFor(() => expect(button("Revise plan with feedback")?.disabled).toBe(true));
    watch.listener({
      status: "live",
      items: [{ id: "other-tab", action: "revise_plan", status: "done", params: {} }],
    });
    await waitFor(() => expect(button("Revise plan with feedback")?.disabled).toBe(false));
    expect(document.body.textContent).toContain("Plan · revision 1");
    typeInto("#fb-plan", "Feedback for the plan I saw");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].params).toMatchObject({
      feedback: "Feedback for the plan I saw",
      climb_id: "c1",
      plan_revision: 1,
      request_id: expect.any(String),
    });
  });

  it("does not retry an uncertain request without an operation key", async () => {
    const { load, requests, ready } = startClimber({
      request: () => Promise.reject(new Error("unknown delivery")),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    button("Go: start climbing")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Its outcome cannot be verified here"),
    );
    expect(button("Retry")).toBeUndefined();
    expect(button("Pick a different target")?.disabled).toBe(true);
    expect(requests).toHaveLength(1);
  });

  it.each([
    { stage: "new", label: "Evaluate feasibility", selector: "#ctx-eval" },
    { stage: "not_feasible", label: "Re-evaluate", selector: "#ctx-reeval" },
    { stage: "planned", label: "Revise plan with feedback", selector: "#fb-plan" },
  ])("interlocks discard after an uncertain $label request", async ({ stage, label, selector }) => {
    const { load, requests, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("offline"), { code: "UNAVAILABLE", operationId: "op1" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...PLANNED, stage } } });
    await waitFor(() => expect(document.querySelector(selector)).not.toBeNull());
    typeInto(selector, "A note");
    button(label)?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(requests[0].params).toMatchObject({
      climb_id: "c1",
      ...(stage === "planned" ? { feedback: "A note", plan_revision: 1 } : { context: "A note" }),
    });
    expect(button("Pick a different target")?.disabled).toBe(true);
    button("Retry")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].params).toEqual(requests[0].params);
  });

  it("unblocks discard after a definite server rejection", async () => {
    const { load, ready } = startClimber({
      request: () =>
        Promise.reject(
          Object.assign(new Error("invalid"), { code: "INVALID_ARGUMENT", operationId: "op1" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    button("Go: start climbing")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Could not send the request"));
    expect(button("Pick a different target")?.disabled).toBe(false);
  });

  it("disables an open Stop confirmation while Pause is awaiting its receipt", async () => {
    let accept: ((value: { actionId: string }) => void) | undefined;
    const { load, requests, finishActions, ready } = startClimber({
      request: () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING } });
    await waitFor(() => expect(button("Stop")).toBeDefined());
    button("Stop")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Stop the climb and wrap up?"));
    button("Pause")?.click();
    await waitFor(() => expect(button("Stop")?.disabled).toBe(true));
    button("Stop")?.click();
    expect(requests).toHaveLength(1);
    expect(document.body.textContent).toContain("Stop the climb and wrap up?");
    accept?.({ actionId: "a1" });
    await waitFor(() => expect(button("Stop")?.disabled).toBe(true));
    finishActions();
    await waitFor(() => expect(button("Stop")?.disabled).toBe(false));
    button("Stop")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1]).toMatchObject({ action: "control_climb", params: { command: "stop" } });
    accept?.({ actionId: "a2" });
  });

  it.each([
    { stage: "climbing", label: "Pause", command: "pause" },
    { stage: "paused", label: "Resume", command: "resume" },
    { stage: "climbing", label: "Stop", command: "stop" },
    { stage: "done", label: "Climb further", command: "resume" },
  ])("sends the $label control command", async ({ stage, label, command }) => {
    const { load, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: { ...CLIMBING, stage } } });
    await waitFor(() => expect(button(label)).toBeDefined());
    button(label)?.click();
    if (label === "Stop") {
      await waitFor(() =>
        expect(document.body.textContent).toContain("Stop the climb and wrap up?"),
      );
      button("Stop")?.click();
    }
    expect(requests).toEqual([{ action: "control_climb", params: { command }, writesBefore: 0 }]);
  });

  it("refuses to discard a freshly started climb", async () => {
    const { load, deletions, collection, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    await collection("climbs").replace("c1", CLIMBING);
    button("Discard")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("already started"));
    expect(deletions).toEqual([]);
  });

  it.each([
    {
      label: "Revise",
      climb: PLANNED,
      selector: "#fb-plan",
      buttonLabel: "Revise plan with feedback",
      collection: "climbs",
      kind: "feedback",
    },
    {
      label: "Go",
      climb: PLANNED,
      selector: "#fb-plan",
      buttonLabel: "Go: start climbing",
      collection: "climbs",
      kind: "go",
    },
    {
      label: "re-evaluation",
      climb: { ...PLANNED, stage: "not_feasible" },
      selector: "#ctx-reeval",
      buttonLabel: "Re-evaluate",
      collection: "climbs",
      kind: "context",
    },
    {
      label: "task answer",
      climb: CLIMBING,
      selector: "#resp-t1",
      buttonLabel: "Approve",
      collection: "tasks",
      kind: "approve",
    },
  ])("retains the $label continuation after request Retry", async (scenario) => {
    const options: ({ idempotencyKey?: string } | undefined)[] = [];
    const { load, writes, requests, ready } = startClimber({
      request: (_action, option) => {
        options.push(option);
        return options.length === 1
          ? Promise.reject(Object.assign(new Error("temporary"), { operationId: "op1" }))
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: scenario.climb },
      tasks: scenario.collection === "tasks" ? { t1: WAITING_TASK } : {},
    });
    await waitFor(() => expect(document.querySelector(scenario.selector)).not.toBeNull());
    typeInto(scenario.selector, "Keep this note");
    button(scenario.buttonLabel)?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(requests).toHaveLength(2);
    expect(options).toEqual([undefined, { idempotencyKey: "op1" }]);
    if (scenario.collection === "tasks") {
      expect(writes[0]).toMatchObject({
        collection: "tasks",
        value: { response: { decision: scenario.kind, text: "Keep this note" } },
      });
    } else {
      expect(writes[0]).toMatchObject({
        collection: "climbs",
        value: { feedback: [{ kind: scenario.kind, text: "Keep this note" }] },
      });
      await waitFor(() =>
        expect((document.querySelector(scenario.selector) as HTMLTextAreaElement).value).toBe(""),
      );
    }
  });

  it.each([
    {
      form: "target",
      collection: "climbs",
      stage: "planned",
      selector: "#own-title",
      label: "Climb this target",
    },
    {
      form: "hypothesis",
      collection: "hypotheses",
      stage: "climbing",
      selector: "#hyp-new",
      label: "Add",
    },
  ])(
    "uses the edited $form draft and a new key after a definite create rejection",
    async (scenario) => {
      const attempts: { value: { title: string; description?: string }; key?: string }[] = [];
      const { load, writes, requests, ready } = startClimber({
        createHook: (name, value, options, create) => {
          if (name !== scenario.collection) return create(value, options);
          attempts.push({ value: JSON.parse(JSON.stringify(value)), key: options.idempotencyKey });
          return attempts.length === 1
            ? Promise.reject(Object.assign(new Error("invalid"), { code: "INVALID_ARGUMENT" }))
            : create(value, options);
        },
      });
      await waitFor(() => expect(ready()).toBe(true));
      await load(scenario.form === "target" ? {} : { climbs: { c1: CLIMBING } });
      await waitFor(() => expect(document.querySelector(scenario.selector)).not.toBeNull());
      typeInto(scenario.selector, "Idea A");
      if (scenario.form === "target") typeInto("#own-desc", "Context A");
      button(scenario.label)?.click();
      await waitFor(() => expect(button("Retry")).toBeDefined());
      typeInto(scenario.selector, "Idea B");
      if (scenario.form === "target") typeInto("#own-desc", "Context B");
      button(scenario.label)?.click();
      await waitFor(() => expect(attempts).toHaveLength(2));
      expect(attempts[0].value.title).toBe("Idea A");
      expect(attempts[1].value.title).toBe("Idea B");
      expect(attempts[0].key).toBeTruthy();
      expect(attempts[1].key).toBeTruthy();
      expect(attempts[1].key).not.toBe(attempts[0].key);
      await waitFor(() => expect(writes).toHaveLength(1));
      expect(writes[0]).toMatchObject({
        collection: scenario.collection,
        value: { title: "Idea B" },
      });
      if (scenario.form === "target") {
        expect(attempts[1].value.description).toBe("Context B");
        await waitFor(() =>
          expect(requests).toEqual([
            {
              action: "evaluate_climb",
              params: { climb_id: writes[0].id, request_id: expect.any(String) },
              writesBefore: 1,
            },
          ]),
        );
      }
    },
  );

  it.each([
    { form: "target", collection: "climbs", selector: "#own-title", label: "Climb this target" },
    { form: "hypothesis", collection: "hypotheses", selector: "#hyp-new", label: "Add" },
  ])(
    "locks normal $form submission after an uncertain create until same-key Retry",
    async (scenario) => {
      const attempts: { value: { title: string }; key?: string }[] = [];
      const { load, requests, ready } = startClimber({
        createHook: (name, value, options, create) => {
          if (name !== scenario.collection) return create(value, options);
          attempts.push({ value: JSON.parse(JSON.stringify(value)), key: options.idempotencyKey });
          if (attempts.length === 1)
            return Promise.reject(
              Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED" }),
            );
          if (attempts.length === 2)
            return Promise.reject(
              Object.assign(new Error("refused"), { code: "PERMISSION_DENIED" }),
            );
          return create(value, options);
        },
      });
      await waitFor(() => expect(ready()).toBe(true));
      await load(scenario.form === "target" ? {} : { climbs: { c1: CLIMBING } });
      await waitFor(() => expect(document.querySelector(scenario.selector)).not.toBeNull());
      typeInto(scenario.selector, "Idea A");
      button(scenario.label)?.click();
      await waitFor(() => expect(button("Retry")).toBeDefined());
      typeInto(scenario.selector, "Idea B");
      expect(button(scenario.label)?.disabled).toBe(true);
      expect(document.body.textContent).toContain("Retry to check the earlier request first");
      button(scenario.label)?.click();
      document
        .querySelector(scenario.selector)
        ?.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter" }));
      expect(attempts).toHaveLength(1);
      expect(requests).toHaveLength(0);
      button("Retry")?.click();
      await waitFor(() => expect(attempts).toHaveLength(2));
      await waitFor(() => expect(button("Retry")).toBeDefined());
      expect(button(scenario.label)?.disabled).toBe(true);
      expect(requests).toHaveLength(0);
      button("Retry")?.click();
      await waitFor(() => expect(attempts).toHaveLength(3));
      expect(attempts[1]).toEqual(attempts[0]);
      expect(attempts[2]).toEqual(attempts[0]);
      if (scenario.form === "target") await waitFor(() => expect(requests).toHaveLength(1));
    },
  );

  it("requests suggested hypotheses from the climb", async () => {
    const { load, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING } });
    await waitFor(() => expect(button("Suggest more")).toBeDefined());
    button("Suggest more")?.click();
    expect(requests).toEqual([{ action: "suggest_hypotheses", params: {}, writesBefore: 0 }]);
  });

  it("retries a lost hypothesis-create receipt with identical payload and key", async () => {
    const attempts: { value: unknown; key: string | undefined }[] = [];
    let saved: TemplateDoc | undefined;
    const htmlOverride = HILL_CLIMBER_HTML.replace(
      "const nowIso = () => new Date().toISOString();",
      "let testClock = 0; const nowIso = () => new Date(1700000000000 + testClock++ * 1000).toISOString();",
    );
    const { load, ready } = startClimber({
      htmlOverride,
      createHook: async (name, value, options, create) => {
        if (name !== "hypotheses") return create(value, options);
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
    await load({ climbs: { c1: CLIMBING } });
    await waitFor(() => expect(document.querySelector("#hyp-new")).not.toBeNull());
    typeInto("#hyp-new", "Try a faster query");
    button("Add")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(attempts).toHaveLength(2));
    expect(attempts[0].key).toBeTruthy();
    expect(attempts[1]).toEqual(attempts[0]);
  });

  it("puts a discarded target's suggestion back on the list", async () => {
    const { load, writes, deletions, deleteOptions, collection, failing, ready } = startClimber({
      loseDeleteReceipt: true,
      replaceHook: (name, id, value, replace, options) =>
        name === "suggestions" && id === "g1" && (value as { status?: string }).status === "open"
          ? Promise.reject(
              Object.assign(new Error("open capacity exceeded"), { code: "CONSTRAINT_VIOLATION" }),
            )
          : replace(id, value, options),
    });
    await waitFor(() => expect(ready()).toBe(true));
    const openSuggestions = Object.fromEntries(
      Array.from({ length: 30 }, (_, index) => [
        `open${index}`,
        { ...SUGGESTION, title: `Open ${index}` },
      ]),
    );
    await load({
      climbs: { c1: PLANNED },
      suggestions: { g1: { ...SUGGESTION, status: "picked" }, ...openSuggestions },
    });

    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(deletions).toEqual([{ collection: "climbs", id: "c1" }]);
    expect(deleteOptions).toEqual([{ ifVersion: "v1" }]);
    failing.suggestions = 1;
    button("Retry")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("What should get better?"));
    await waitFor(() => expect(document.body.textContent).toContain("write failed"));
    expect(button("Retry")).toBeDefined();
    button("Retry")?.click();
    expect(deletions).toEqual([{ collection: "climbs", id: "c1" }]);
    expect(await collection("climbs").get("c1")).toBeNull();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "saved" },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-omnigent-ref="suggestions/g1"]')?.textContent).toContain(
        "Saved",
      ),
    );
    const restored = (await collection("suggestions").get("g1"))?.value;
    const reloaded = startClimber();
    await waitFor(() => expect(reloaded.ready()).toBe(true));
    await reloaded.load({ suggestions: { g1: restored, ...openSuggestions } });
    await waitFor(() =>
      expect(document.querySelector('[data-omnigent-ref="suggestions/g1"]')?.textContent).toContain(
        "Saved",
      ),
    );
  });

  it("offers a stranded picked suggestion again after reload at open capacity", async () => {
    const openSuggestions = Object.fromEntries(
      Array.from({ length: 30 }, (_, index) => [
        `open${index}`,
        { ...SUGGESTION, title: `Open ${index}` },
      ]),
    );
    const { load, writes, ready } = startClimber({
      replaceHook: (name, id, value, replace, options) =>
        name === "suggestions" && id === "g1" && (value as { status?: string }).status === "open"
          ? Promise.reject(
              Object.assign(new Error("open capacity exceeded"), { code: "CONSTRAINT_VIOLATION" }),
            )
          : replace(id, value, options),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: { ...SUGGESTION, status: "picked" }, ...openSuggestions } });
    await waitFor(() => expect(button("Offer again")).toBeDefined());
    button("Offer again")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "saved" },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-omnigent-ref="suggestions/g1"]')?.textContent).toContain(
        "Saved",
      ),
    );
  });

  it("retains a not-feasible verdict when discarding the target", async () => {
    const { load, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: { ...PLANNED, stage: "not_feasible" } },
      suggestions: { g1: { ...SUGGESTION, status: "picked" } },
    });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "not_feasible" },
    });
  });

  it("does not offer an orphan suggestion when a fresh read finds a target", async () => {
    const { load, writes, pages, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: { ...SUGGESTION, status: "picked" } } });
    await waitFor(() => expect(button("Offer again")).toBeDefined());
    pages.climbs = {
      "": { items: [], nextCursor: "p2" },
      p2: { items: [{ id: "c2", version: "v1", value: PLANNED }], nextCursor: null },
    };
    button("Offer again")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("A target already exists"));
    expect(writes).toHaveLength(0);
  });

  it("leaves an orphan suggestion unchanged when target pagination cannot finish", async () => {
    const { load, writes, pages, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: { ...SUGGESTION, status: "picked" } } });
    await waitFor(() => expect(button("Offer again")).toBeDefined());
    pages.climbs = Object.fromEntries(
      Array.from({ length: 10 }, (_, index) => [
        index ? `p${index}` : "",
        { items: [], nextCursor: `p${index + 1}` },
      ]),
    );
    button("Offer again")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Could not verify whether a target exists"),
    );
    expect(writes).toHaveLength(0);
  });

  it("does not restore picked suggestions when another target exists", async () => {
    const { load, writes, pages, ready } = startClimber({ loseDeleteReceipt: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: PLANNED },
      suggestions: { g1: { ...SUGGESTION, status: "picked" } },
    });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    pages.climbs = {
      "": { items: [], nextCursor: "p2" },
      p2: { items: [{ id: "c2", version: "v1", value: PLANNED }], nextCursor: null },
    };
    button("Retry")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Another target exists"));
    expect(writes).toHaveLength(0);
  });

  it("keeps its steady-state polling within the space bridge's request budget", () => {
    // A steady-state configuration guard, not a strict rolling-window maximum. Per minute it
    // counts every collection's first-page polls, each continuation walk's extra pages, and the
    // action-progress watches.
    const minute = 60000;
    const poll = /const POLL_INTERVAL_MS = \{([^}]*)\}/.exec(HILL_CLIMBER_HTML)?.[1] ?? "";
    const intervals = Object.fromEntries(
      [...poll.matchAll(/(\w+): (\d+)/g)].map((match) => [match[1], Number(match[2])]),
    );
    expect(Object.keys(intervals).sort()).toEqual([...COLLECTIONS].sort());
    const walkEveryMs = Number(/const WALK_EVERY_MS = (\d+)/.exec(HILL_CLIMBER_HTML)?.[1]);
    expect(HILL_CLIMBER_HTML).toContain("walkEveryMs: WALK_EVERY_MS");
    const extraPages = Number(/var MAX_EXTRA_PAGES = (\d+)/.exec(SPACE_KIT_HELPERS)?.[1]);
    const firstPages = Object.values(intervals).reduce((sum, ms) => sum + minute / ms, 0);
    const walks = Object.keys(intervals).length * (minute / walkEveryMs) * extraPages;
    // Action progress: one general watch plus tracked batches of at most 20 IDs each
    // (modeled at up to 40 open actions), all at the kit's fastest progress-watch interval.
    const progressIntervals = [...SPACE_INTERACTION_HELPERS.matchAll(/intervalMs: (\d+)/g)].map(
      (match) => Number(match[1]),
    );
    expect(progressIntervals.length).toBeGreaterThanOrEqual(2);
    const progressInterval = Math.min(...progressIntervals);
    const progress = (1 + Math.ceil(40 / 20)) * (minute / progressInterval);
    expect(Math.round(firstPages + walks + progress)).toBeLessThanOrEqual(180);
    // The climb that drives the page keeps the fastest first-page poll.
    expect(intervals.climbs).toBe(Math.min(...Object.values(intervals)));
  });

  it("shows an example climb in a template preview, with its controls off", async () => {
    const old = '{ text: "Go", kind: "go", at: "2026-11-24T10:15:00Z" }]';
    const replacement =
      '{ text: "Go", kind: "go", at: "2026-11-24T10:15:00Z" }, { text: "Fourth example" }, { text: "Fifth example" }]';
    expect(HILL_CLIMBER_HTML).toContain(old);
    const { load, writes, ready } = startClimber({
      preview: true,
      htmlOverride: HILL_CLIMBER_HTML.replace(old, replacement),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("Example climb."));
    expect(document.body.textContent).toContain("Waiting on you (3)");
    expect(byId("needs-t7").textContent).toContain("Blocked");
    const blockedButtons = [...byId("needs-t7").querySelectorAll("button")];
    expect(blockedButtons.length).toBeGreaterThanOrEqual(3);
    expect(blockedButtons.every((candidate) => candidate.disabled)).toBe(true);
    expect(button("Approve")?.disabled).toBe(true);
    expect(button("Pause")?.disabled).toBe(true);
    await waitFor(() => expect(button("Show all (5)")).toBeDefined());
    expect(button("Show all (5)")?.disabled).toBe(false);
    button("Show all (5)")?.click();
    await waitFor(() => expect(button("Show fewer")).toBeDefined());
    expect(document.querySelector('section[aria-label="Conversation"]')?.textContent).toContain(
      "Also watch the error rate",
    );
    expect(writes).toHaveLength(0);
  });
});

describe("hill climber revision", () => {
  it("uses only schema keywords the server accepts", () => {
    const schemas = [
      ...Object.values(HILL_CLIMBER_REVISION.collections),
      ...(HILL_CLIMBER_REVISION.actions ?? []).map((action) => action.params),
    ];
    for (const schema of schemas) {
      for (const keyword of schemaKeywords(schema)) {
        expect(SERVER_SCHEMA_KEYWORDS).toContain(keyword);
      }
    }
  });

  it("fits the server's limits", () => {
    expect(new TextEncoder().encode(HILL_CLIMBER_HTML).length).toBeLessThanOrEqual(1024 * 1024);
    expect(new TextEncoder().encode(HILL_CLIMBER_REVISION.guide ?? "").length).toBeLessThanOrEqual(
      16 * 1024,
    );
    expect(Object.keys(HILL_CLIMBER_REVISION.collections).length).toBeLessThanOrEqual(16);
    expect(jsonBytes(HILL_CLIMBER_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    for (const action of HILL_CLIMBER_REVISION.actions ?? []) {
      expect(action.description.length).toBeLessThanOrEqual(2000);
    }
  });

  it("declares every action the page requests", () => {
    const requested = new Set(
      [...HILL_CLIMBER_HTML.matchAll(/\bact\([^,]+, "([a-z_]+)"/g)].map((match) => match[1]),
    );
    expect([...requested].sort()).toEqual(
      HILL_CLIMBER_REVISION.actions?.map((action) => action.name).sort(),
    );
  });

  it("binds start approval to the climb and plan revision", () => {
    const action = HILL_CLIMBER_REVISION.actions?.find((item) => item.name === "start_climb");
    const properties = action?.params?.properties as Record<string, unknown>;
    expect(properties.climb_id).toEqual({ type: "string", minLength: 1, maxLength: 100 });
    expect(properties.plan_revision).toEqual({ type: "number", minimum: 1 });
    for (const name of ["evaluate_climb", "revise_plan", "start_climb"]) {
      const params = HILL_CLIMBER_REVISION.actions?.find((item) => item.name === name)?.params;
      expect((params?.properties as Record<string, unknown> | undefined)?.request_id).toEqual({
        type: "string",
        minLength: 1,
        maxLength: 100,
      });
      expect(params?.required ?? []).not.toContain("request_id");
    }
    expect(action?.params?.required ?? []).not.toContain("climb_id");
    expect(action?.params?.required ?? []).not.toContain("plan_revision");
    expect(action?.description).toMatch(
      /params\.climb_id and params\.plan_revision[^.]*does not match/,
    );
    expect(action?.description).toMatch(/plan changed[^.]*review/i);
    expect(action?.description).toMatch(/ifVersion/);
  });

  it("binds plan feedback and evaluation context to the viewed target", () => {
    const revise = HILL_CLIMBER_REVISION.actions?.find((item) => item.name === "revise_plan");
    const evaluate = HILL_CLIMBER_REVISION.actions?.find((item) => item.name === "evaluate_climb");
    const reviseProperties = revise?.params?.properties as Record<string, unknown>;
    const evaluateProperties = evaluate?.params?.properties as Record<string, unknown>;
    const climbId = { type: "string", minLength: 1, maxLength: 100 };
    expect(reviseProperties.climb_id).toEqual(climbId);
    expect(reviseProperties.plan_revision).toEqual({ type: "number", minimum: 1 });
    expect(revise?.params?.required ?? []).not.toContain("climb_id");
    expect(revise?.params?.required ?? []).not.toContain("plan_revision");
    expect(revise?.description).toMatch(/climb_id or params\.plan_revision[^.]*does not match/);
    expect(revise?.description).toMatch(/leave the plan unchanged[^.]*feedback[^.]*plan changed/);
    expect(revise?.description).toMatch(/report `done`[^.]*review the current plan[^.]*again/);
    expect(revise?.description).toMatch(/if_version[^.]*conflict re-read and re-check the binding/);
    expect(evaluateProperties.climb_id).toEqual(climbId);
    expect(evaluate?.params?.required ?? []).not.toContain("climb_id");
    expect(evaluate?.description).toMatch(/climb_id[^.]*does not match[^.]*leave it unchanged/);
    expect(evaluate?.description).toMatch(/conflicts before applying changes/);
  });

  it("routes task answers through the loop and has the loop relay to its worker", () => {
    const action =
      HILL_CLIMBER_REVISION.actions?.find((item) => item.name === "respond_to_task")?.description ??
      "";
    expect(action).toMatch(/stage is `new`, `evaluating`, `planned` or `not_feasible`/);
    expect(action).toMatch(
      /no `owner_session_id`[^.]*receiving space session handles this answer itself/,
    );
    expect(action).toMatch(/no owner or loop is required/i);
    expect(action).toMatch(/pre-start[^.]*params\.answer_id[^.]*missing[^.]*do not act/i);
    expect(action).toMatch(/pre-start[^.]*revision[^.]*move the task on/i);
    expect(action).toMatch(/if Go set an owner[^.]*owner checks[^.]*loop/i);
    expect(action).toMatch(/Otherwise compare this session ID[^.]*owner_session_id/);
    expect(action).toMatch(/task ID and answer to the loop session/);
    expect(action).toMatch(/loop relays it to the worker/);
    expect(action).toMatch(/Do not send directly to the task's session/);
    expect(action).toMatch(/params has asked_at but the task does not/i);
    expect(action).toMatch(/task has asked_at but params does not/i);
    expect(action).toMatch(/both[^.]*asked_at[^.]*differ/i);
    expect(action).toMatch(
      /both timestamps are absent, require params\.question to match the question digest/i,
    );
    expect(action).toMatch(/Leave the task waiting, add nothing to it and report `done`/);
    expect(action).toMatch(/ifVersion/);
    expect(action).toMatch(/response\.answer_id[^.]*params\.answer_id/);
    expect(action).toMatch(/before forwarding or acting/i);
    expect(action).toMatch(/That question was already answered/);
    expect(HILL_CLIMBER_TASK_SCHEMA.properties.response.properties.answer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect(HILL_CLIMBER_TASK_SCHEMA.properties.asked_at).toEqual({ type: "string", maxLength: 40 });
    const params = HILL_CLIMBER_REVISION.actions?.find(
      (item) => item.name === "respond_to_task",
    )?.params;
    expect((params?.properties as Record<string, unknown> | undefined)?.asked_at).toEqual({
      type: "string",
      maxLength: 40,
    });
    expect(params?.required).not.toContain("asked_at");
    expect((params?.properties as Record<string, unknown> | undefined)?.answer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect(params?.required).not.toContain("answer_id");
    expect((params?.properties as Record<string, unknown> | undefined)?.question).toEqual({
      type: "string",
      maxLength: 64,
    });
    expect(params?.required).not.toContain("question");
    expect(HILL_CLIMBER_REVISION.guide).toMatch(/response\.answer_id[^.]*params\.answer_id/);
    expect(HILL_CLIMBER_REVISION.guide).toMatch(/Set `asked_at` to a new ISO 8601 UTC timestamp/);
    expect(HILL_CLIMBER_REVISION.guide).toMatch(/removing `response` to ask again/);
    expect(action).toMatch(/blocked task/);
    expect(action).toMatch(/owner_session_id/);
    expect(action).toMatch(/response\.answer_id[^.]*params\.answer_id/);
    expect(action).toMatch(/remove[^.]*response[^.]*if_version/);
    expect(action).toMatch(
      /If refused[\s\S]*nonempty response\.answer_id[\s\S]*remove only[\s\S]*Then report `done`[\s\S]*Otherwise reject/,
    );
    expect(action).toMatch(/re-read on conflict and leave other responses alone/);
    expect(action).toMatch(/not this session's child[^.]*same ID-only cleanup/);
    expect(action).toMatch(/only the person who started the climb/i);
    const control =
      HILL_CLIMBER_REVISION.actions?.find((item) => item.name === "control_climb")?.description ??
      "";
    expect(control).toMatch(/owner_session_id/);
    expect(control).toMatch(/must not start[^.]*loop/i);
    expect(control).toMatch(/not this session's child[^.]*do not change state or cancel timers/);
    const guide = HILL_CLIMBER_REVISION.guide ?? "";
    const ownerSection = guide.slice(
      guide.indexOf("## Single-owner climb"),
      guide.indexOf("## Flow"),
    );
    const waitingSection = guide.slice(
      guide.indexOf("## Waiting on the person"),
      guide.indexOf("## Running the climb"),
    );
    expect(ownerSection).toMatch(/Once `owner_session_id` is set[^.]*only that session/i);
    expect(ownerSection).toMatch(
      /Before Go[^.]*receiving space session[^.]*without an owner or loop/i,
    );
    expect(waitingSection).toMatch(/pre-start[^.]*answer_id[^.]*plan[^.]*revision/i);
    expect(waitingSection).toMatch(/After Go[^.]*loop and worker/i);
    expect(guide).toMatch(/not server-enforced/i);
    expect(guide).toMatch(/records their answer briefly/i);
    expect(HILL_CLIMBER_REVISION.guide).toMatch(/`blocked`[^\n]*Waiting on you/);
    expect(HILL_CLIMBER_REVISION.guide).toMatch(/`blocked`[^\n]*`options`/);
    expect(HILL_CLIMBER_REVISION.guide).toMatch(
      /loop receives the task ID and answer[^.]*relays them with sys_session_send to the worker/,
    );
  });

  it("adopts copied climbs without touching the original loop or timer", () => {
    const action = (name: string) =>
      HILL_CLIMBER_REVISION.actions?.find((entry) => entry.name === name)?.description ?? "";
    const guide = HILL_CLIMBER_REVISION.guide ?? "";
    expect(HILL_CLIMBER_CLIMB_SCHEMA.properties.owner_space_id).toEqual({
      type: "string",
      maxLength: 100,
    });
    expect(action("start_climb")).toMatch(/owner_space_id[^.]*this space/i);
    for (const name of ["respond_to_task", "control_climb"]) {
      expect(action(name)).toMatch(/owner_space_id[^.]*differs[^.]*adopt/i);
    }
    expect(guide).toMatch(/owner_space_id[^.]*differs[^.]*copied/i);
    expect(guide).toMatch(/clear `stall_timer_id` without calling sys_timer_cancel/i);
    expect(guide).toMatch(/never message the source's loop/i);
    expect(guide).toMatch(
      /repair copied tasks with `if_version`[^.]*clear their source `session_id`/i,
    );
    expect(guide).toMatch(/owner_session_id[^.]*owner_space_id[^.]*using `if_version`/i);
    expect(guide).toMatch(/`climbing`[^.]*`paused`[^.]*feedback[^.]*status_note/i);
    expect(guide).toMatch(/`running`[^.]*`todo`[^.]*note/i);
    expect(guide).toMatch(
      /`ship`[^.]*pull request or rollout[^.]*`blocked`[^.]*`ask`[^.]*options/i,
    );
    expect(guide).toMatch(/same space[^.]*non-owner[^.]*refuse/i);
    expect(guide).toMatch(/answer[^.]*paused loop[^.]*relay/i);
    const stallSection = guide.slice(
      guide.indexOf("## Checking for stalls"),
      guide.indexOf("## Conventions"),
    );
    expect(stallSection).toMatch(/copied[^.]*source[^.]*timer/i);
  });

  it("has the space session, not the loop, run an hourly stall check that ends with the climb", () => {
    const guide = HILL_CLIMBER_REVISION.guide ?? "";
    const actionText = (name: string) =>
      HILL_CLIMBER_REVISION.actions?.find((action) => action.name === name)?.description ?? "";
    const stallSection = guide.slice(
      guide.indexOf("## Checking for stalls"),
      guide.indexOf("## Conventions"),
    );
    expect(stallSection).toMatch(/sys_timer_set with `seconds` 3600, `repeat` true/);
    expect(stallSection).toMatch(/the loop session must not own it/);
    expect(stallSection).toMatch(/paused, stopped or done[^.]*cancel the timer/);
    expect(actionText("start_climb")).toMatch(
      /in this session and not the loop session, set the hourly stall check/,
    );
    expect(actionText("start_climb")).toMatch(/owner_session_id/);
    expect(HILL_CLIMBER_CLIMB_SCHEMA.properties.owner_session_id).toEqual({
      type: "string",
      maxLength: 100,
    });
    expect(actionText("control_climb")).toMatch(/Pause and stop cancel the stall check's timer/);
    expect(actionText("control_climb")).toMatch(/resume sets it again/);
  });

  it("has the loop ship each kept change through review and rollout and measure it before calling it done", () => {
    const guide = HILL_CLIMBER_REVISION.guide ?? "";
    const shipping = guide.slice(
      guide.indexOf("## Shipping a win"),
      guide.indexOf("## Working in parallel"),
    );
    expect(shipping).toMatch(/not finished when its pull request opens, or when it merges/);
    expect(shipping).toMatch(/address review comments/);
    expect(shipping).toMatch(/Follow it through the release/);
    expect(shipping).toMatch(/Measure where the metric lives/);
    expect(shipping).toMatch(/Only then set the ship task `done`/);
    expect(shipping).toMatch(/Never mark it `done` or `skipped` just to end a turn/);
    expect(guide).toMatch(/finish shipping and measuring the kept changes first/);
    const startClimb =
      HILL_CLIMBER_REVISION.actions?.find((action) => action.name === "start_climb")?.description ??
      "";
    expect(startClimb).toMatch(/done only once it is reviewed, merged, rolled out and measured/);
  });

  it("keeps one climb per space", () => {
    expect(HILL_CLIMBER_REVISION.constraints).toContainEqual(
      expect.objectContaining({
        name: "one_climb",
        kind: "max_records",
        collection: HILL_CLIMBER_CLIMBS_COLLECTION,
        max: 1,
      }),
    );
  });
});
