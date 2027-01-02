import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  HILL_CLIMBER_CLIMBS_COLLECTION,
  HILL_CLIMBER_CLIMB_SCHEMA,
  HILL_CLIMBER_GUIDE,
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
  /** Reads of the target that fail next, to exercise the confirming read. */
  const failingReads = { count: 0 };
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
      get: (id: string) => {
        if (name === "climbs" && failingReads.count > 0) {
          failingReads.count -= 1;
          return Promise.reject(new Error("read failed"));
        }
        return deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id);
      },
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
  /** Omnigent's report of the sessions waiting for the viewer, and each Answer it was asked for. */
  const pendingInput = {
    starts: 0,
    listener: null as
      ((items: { sessionId: string }[], change: { answeredSessionIds: string[] }) => void) | null,
    onError: null as ((error: Error) => void) | null,
    shown: [] as { sessionId: string; anchor: Element }[],
    report: (sessionIds: string[], answeredSessionIds: string[] = []) =>
      pendingInput.listener?.(
        sessionIds.map((sessionId) => ({ sessionId })),
        { answeredSessionIds },
      ),
  };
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
    sessions: {
      canList: true,
      onPendingInputChange: (
        listener: (
          items: { sessionId: string }[],
          change: { answeredSessionIds: string[] },
        ) => void,
        onError: (error: Error) => void,
      ) => {
        pendingInput.starts += 1;
        pendingInput.listener = listener;
        pendingInput.onError = onError;
        return () => {
          pendingInput.listener = null;
        };
      },
      showPendingInput: (sessionId: string, options: { anchor: Element }) => {
        pendingInput.shown.push({ sessionId, anchor: options.anchor });
        return Promise.resolve({ answered: true });
      },
      pendingInputChip: (
        sessionId: string,
        options?: { label?: string; onClose?: (r: { answered: boolean }) => void },
      ) => {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.setAttribute("data-omnigent-pending-input-chip", "");
        chip.textContent = options?.label ?? "Needs response";
        chip.addEventListener("click", () => {
          pendingInput.shown.push({ sessionId, anchor: chip });
          options?.onClose?.({ answered: true });
        });
        return chip;
      },
    },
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
    failReads: (count: number) => {
      failingReads.count = count;
    },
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
    pendingInput,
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
      // The collapsed plan takes the plan card's heading style, as the open plan does.
      expect(plan?.classList.contains("plan-card")).toBe(true);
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
    await waitFor(() => expect(document.querySelector("h2")?.textContent).toBe(PLANNED.title));
    // The setup steps show until the climb starts.
    expect(document.querySelector(".stepper") !== null).toBe(stage === "planned");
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
    await load({ climbs: { c1: scenario.climb } });
    await waitFor(() => expect(document.querySelector(scenario.selector)).not.toBeNull());
    typeInto(scenario.selector, "Keep this note");
    button(scenario.buttonLabel)?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(requests).toHaveLength(2);
    expect(options).toEqual([undefined, { idempotencyKey: "op1" }]);
    expect(writes[0]).toMatchObject({
      collection: "climbs",
      value: { feedback: [{ kind: scenario.kind, text: "Keep this note" }] },
    });
    await waitFor(() =>
      expect((document.querySelector(scenario.selector) as HTMLTextAreaElement).value).toBe(""),
    );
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

  it("shows Answer for a task whose session Omnigent reports waiting, and Answer shows its question", async () => {
    const { load, requests, writes, pendingInput, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: { ...WAITING_TASK, session_id: "w1" } } });

    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    // Clicking the SDK-provided Needs approval chip opens the session's answer UI directly.
    const chip = byId("needs-t1").querySelector<HTMLButtonElement>(
      "button[data-omnigent-pending-input-chip]",
    );
    expect(chip?.textContent).toBe("Needs approval");
    chip?.click();
    expect(pendingInput.shown).toEqual([{ sessionId: "w1", anchor: chip }]);
    pendingInput.shown.length = 0;

    // Seeing which sessions wait starts on a click, where Omnigent asks the viewer.
    expect(pendingInput.starts).toBe(0);
    expect(button("Answer")).toBeUndefined();
    button("Show what to answer")?.click();
    expect(pendingInput.starts).toBe(1);
    pendingInput.report(["w1"]);
    await waitFor(() => expect(byId("answer-t1")).not.toBeNull());
    expect(byId("needs-t1").textContent).toContain("Awaiting response");
    expect(button("Show what to answer")).toBeUndefined();
    // The task list's badge and button go to it.
    button("Review and approve")?.click();
    expect(document.activeElement).toBe(byId("answer-t1"));
    expect(byId("needs-t1").classList.contains("flash")).toBe(true);

    byId("answer-t1").click();
    expect(pendingInput.shown).toEqual([{ sessionId: "w1", anchor: byId("answer-t1") }]);
    // Nothing goes through the space: no action, no record written.
    expect(requests).toEqual([]);
    expect(writes).toEqual([]);
  });

  it("shows an answered request as answered, once its session no longer waits", async () => {
    const { load, pendingInput, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: { ...WAITING_TASK, session_id: "w1" } } });
    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    button("Show what to answer")?.click();
    pendingInput.report(["w1"]);
    await waitFor(() => expect(byId("answer-t1")).not.toBeNull());

    // Answered in the session: the report drops the session and names it as answered. The agent
    // has not rewritten the task yet, so the space says so instead of asking again.
    pendingInput.report([], ["w1"]);
    await waitFor(() =>
      expect(document.body.textContent).toContain("Answered · the agent is continuing"),
    );
    expect(document.getElementById("needs-t1")).toBeNull();
    expect(document.body.textContent).not.toContain("Waiting on you (1)");
    expect(button("Answer")).toBeUndefined();
  });

  it("counts a running task whose session asks, and answers it in that session", async () => {
    const { load, pendingInput, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    // t2 keeps the panel, and its Show what to answer button, on the page.
    await load({
      climbs: { c1: CLIMBING },
      tasks: {
        t1: { ...WAITING_TASK, status: "running", session_id: "w1" },
        t2: { ...WAITING_TASK, title: "Ask about the target", status: "needs_input" },
      },
    });
    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    button("Show what to answer")?.click();
    pendingInput.report(["w1"]);
    await waitFor(() => expect(byId("answer-t1")).not.toBeNull());
    expect(document.body.textContent).toContain("Waiting on you (2)");
    // Answered in the session; the agent has not touched the running record.
    pendingInput.report([], ["w1"]);
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    await waitFor(() =>
      expect(document.body.textContent).toContain("Answered · the agent is continuing"),
    );
  });

  it("keeps the task's own record in charge until Omnigent has reported its waiting sessions", async () => {
    const { load, pendingInput, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: { ...WAITING_TASK, session_id: "w1" } } });
    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    button("Show what to answer")?.click();
    // Omnigent has not reported yet, so an empty list says nothing about the session.
    expect(pendingInput.starts).toBe(1);
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    expect(button("Answer")).toBeUndefined();
    expect(document.body.textContent).not.toContain("Answered · the agent is continuing");
  });

  it("shows the answered label only until the task's record changes", async () => {
    const { load, pendingInput, collection, listeners, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: { ...WAITING_TASK, session_id: "w1" } } });
    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    button("Show what to answer")?.click();
    pendingInput.report(["w1"]);
    await waitFor(() => expect(byId("answer-t1")).not.toBeNull());
    pendingInput.report([], ["w1"]);
    await waitFor(() =>
      expect(document.body.textContent).toContain("Answered · the agent is continuing"),
    );
    // The agent rewrites the task: its record now says what it does next.
    await collection("tasks").replace("t1", {
      ...WAITING_TASK,
      session_id: "w1",
      status: "running",
      ask: undefined,
    });
    const rewritten = await collection("tasks").get("t1");
    listeners.tasks?.({ status: "live", items: [rewritten], nextCursor: null } as never);
    await waitFor(() =>
      expect(document.body.textContent).not.toContain("Answered · the agent is continuing"),
    );
    expect(document.body.textContent).not.toContain("Waiting on you (1)");
  });

  it("keeps a waiting task visible via its record when its session was never observed waiting in the sidebar report", async () => {
    const { load, pendingInput, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: CLIMBING },
      tasks: {
        t1: { ...WAITING_TASK, status: "needs_input", session_id: "unloaded-session" },
      },
    });
    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    button("Show what to answer")?.click();
    // An empty sidebar report does not drop an unobserved session or claim it was answered.
    pendingInput.report([]);
    await waitFor(() =>
      expect(byId("needs-t1").textContent).toContain("Blocked · open its session to answer"),
    );
    expect(document.body.textContent).toContain("Waiting on you (1)");
    expect(document.body.textContent).not.toContain("Answered · the agent is continuing");
    expect(document.getElementById("answer-t1")).toBeNull();
    expect(
      [...byId("needs-t1").querySelectorAll("button")].some(
        (b) => b.textContent === "Open session",
      ),
    ).toBe(true);
  });

  it("answers in each session once the viewer does not let the space see their sessions", async () => {
    const { load, pendingInput, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: { ...WAITING_TASK, session_id: "w1" } } });
    await waitFor(() => expect(button("Show what to answer")).toBeDefined());
    button("Show what to answer")?.click();
    pendingInput.onError?.(Object.assign(new Error("not allowed"), { code: "PERMISSION_DENIED" }));
    await waitFor(() =>
      expect(document.body.textContent).toContain("This space can't see your sessions"),
    );
    expect(button("Open session")).toBeDefined();
    // The viewer can ask again.
    button("Show what to answer")?.click();
    expect(pendingInput.starts).toBe(2);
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
    // The example shows what waits, without an Answer: there is no session to show.
    expect(byId("needs-t7").textContent).toContain("Blocked");
    expect(byId("needs-t7").textContent).toContain("Awaiting response");
    expect(document.querySelectorAll(".needs-item button")).toHaveLength(0);
    // Nor does it ask to see the viewer's real sessions.
    expect(button("Show what to answer")).toBeUndefined();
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

describe("hill climber failed actions", () => {
  const EVALUATING = { title: PLANNED.title, stage: "evaluating", source: "suggested" };
  const FAILED_EVALUATION = {
    id: "a-eval",
    action: "evaluate_climb",
    status: "failed",
    summary: "The benchmark script was not found.",
    params: { climb_id: "c1" },
    requestedAt: "2026-12-02T10:00:00Z",
  };

  it("says why an interrupted action stopped in words, and shows no text for other reasons", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    const interrupted = (reason: string) =>
      page.actionWatches[0].listener({
        status: "live",
        items: [{ ...FAILED_EVALUATION, status: "interrupted", reason, summary: null }],
      } as never);
    interrupted("not_started");
    await waitFor(() => expect(document.body.textContent).toContain("Didn't start"));
    // The same action, only its reason changes: the page shows the new reason.
    interrupted("runner_offline");
    await waitFor(() => expect(document.body.textContent).toContain("Lost its session's host"));
    expect(document.body.textContent).not.toContain("Didn't start");
    // A reason outside the list, or an inherited property name, shows no text of its own.
    interrupted("some_unlisted_reason");
    await waitFor(() => expect(document.body.textContent).toContain("Ended: interrupted"));
    expect(document.body.textContent).not.toContain("unlisted");
    interrupted("constructor");
    await waitFor(() => expect(document.body.textContent).not.toContain("Lost its session's host"));
    expect(document.body.textContent).toContain("Ended: interrupted");
    expect(document.body.textContent).not.toContain("function");
  });

  it("shows a failed evaluation and offers Evaluate again, not discard, when the page did not send it", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    page.actionWatches[0].listener({ status: "live", items: [FAILED_EVALUATION] } as never);
    await waitFor(() =>
      expect(document.body.textContent).toContain("The benchmark script was not found."),
    );
    expect(document.body.textContent).toContain("Ended: failed");
    // The page confirms the stop with a fresh read of the target before it offers recovery.
    await waitFor(() => expect(button("Evaluate again")).toBeDefined());
    expect(document.body.textContent).not.toContain("The agent is evaluating");
    // Another editor may be evaluating the same target: the page does not offer deletion here.
    expect(button("Pick a different target")).toBeUndefined();
    expect(page.deletions).toEqual([]);
    expect(page.requests).toHaveLength(0);
  });

  it("shows a saved verdict instead of offering retry when the action finishes before the target updates", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    // The verdict is saved, but this page has not received the record yet.
    await page.collection("climbs").replace("c1", PLANNED);
    page.actionWatches[0].listener({
      status: "live",
      items: [{ ...FAILED_EVALUATION, status: "done", summary: "Plan drafted." }],
    } as never);
    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    expect(button("Evaluate again")).toBeUndefined();
    expect(document.body.textContent).not.toContain("did not finish");
    expect(page.requests).toHaveLength(0);
  });

  it("hides recovery when a newer evaluation starts, and offers it again only once that one is confirmed", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    page.actionWatches[0].listener({ status: "live", items: [FAILED_EVALUATION] } as never);
    await waitFor(() => expect(button("Evaluate again")).toBeDefined());
    const newer = {
      id: "a-eval-2",
      action: "evaluate_climb",
      params: { climb_id: "c1" },
      requestedAt: "2026-12-02T10:05:00Z",
    };
    page.actionWatches[0].listener({
      status: "live",
      items: [{ ...newer, status: "running" }],
    } as never);
    await waitFor(() => expect(button("Evaluate again")).toBeUndefined());
    expect(document.body.textContent).toContain("Checking the metric");
    page.actionWatches[0].listener({
      status: "live",
      items: [{ ...newer, status: "done", summary: "No verdict." }],
    } as never);
    await waitFor(() => expect(button("Evaluate again")).toBeDefined(), { timeout: 4000 });
  });

  it("keeps recovery unavailable until the confirming read succeeds", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    page.failReads(1);
    page.actionWatches[0].listener({ status: "live", items: [FAILED_EVALUATION] } as never);
    await waitFor(() =>
      expect(document.body.textContent).toContain("The benchmark script was not found."),
    );
    expect(button("Evaluate again")).toBeUndefined();
    // The page retries the read on its own, and offers recovery once it succeeds.
    await waitFor(() => expect(button("Evaluate again")).toBeDefined(), { timeout: 4000 });
    expect(page.requests).toHaveLength(0);
  });

  it("Evaluate again asks for a fresh evaluation of the same target", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    page.actionWatches[0].listener({ status: "live", items: [FAILED_EVALUATION] } as never);
    await waitFor(() => expect(button("Evaluate again")).toBeDefined());
    typeInto("#ctx-eval", "Use the staging bench");
    button("Evaluate again")?.click();
    await waitFor(() => expect(page.requests).toHaveLength(1));
    expect(page.requests[0].action).toBe("evaluate_climb");
    expect(page.requests[0].params).toMatchObject({
      climb_id: "c1",
      context: "Use the staging bench",
    });
  });

  it("waits for the evaluation's status before offering retry or discard", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: EVALUATING } });
    // Progress has not loaded yet: the evaluation may still be running elsewhere.
    await waitFor(() => expect(document.body.textContent).toContain("The agent is evaluating"));
    expect(button("Evaluate again")).toBeUndefined();
    expect(button("Pick a different target")).toBeUndefined();
    page.actionWatches[0].listener({
      status: "live",
      items: [{ ...FAILED_EVALUATION, status: "running" }],
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Checking the metric"));
    expect(button("Evaluate again")).toBeUndefined();
    expect(button("Pick a different target")).toBeUndefined();
    expect(page.requests).toHaveLength(0);
  });

  it("shows a failed revision on the plan after a reload, and the plan stays ready for Go", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: PLANNED } });
    page.actionWatches[0].listener({
      status: "live",
      items: [
        {
          id: "a-rev",
          action: "revise_plan",
          status: "failed",
          summary: "The revised plan could not be saved.",
          params: { climb_id: "c1", feedback: "Shorter" },
        },
      ],
    } as never);
    await waitFor(() =>
      expect(document.body.textContent).toContain("The revised plan could not be saved."),
    );
    expect(button("Go: start climbing")?.disabled).toBe(false);
  });

  it("shows a failed pause in the climbing view", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: CLIMBING } });
    page.actionWatches[0].listener({
      status: "live",
      items: [
        {
          id: "a-ctl",
          action: "control_climb",
          status: "failed",
          summary: "Pausing failed: the loop did not stop.",
          params: { command: "pause" },
        },
      ],
    } as never);
    await waitFor(() =>
      expect(document.body.textContent).toContain("Pausing failed: the loop did not stop."),
    );
    expect(button("Pause")?.disabled).toBe(false);
  });

  it("drops a failed pause once a later request succeeds", async () => {
    const page = startClimber();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ climbs: { c1: CLIMBING } });
    page.actionWatches[0].listener({
      status: "live",
      items: [
        {
          id: "a-ctl",
          action: "control_climb",
          status: "failed",
          summary: "Pausing failed: the loop did not stop.",
          params: { command: "pause" },
          requestedAt: "2026-12-03T10:01:00Z",
        },
      ],
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Pausing failed"));
    page.actionWatches[0].listener({
      status: "live",
      items: [
        {
          id: "a-ctl",
          action: "control_climb",
          status: "failed",
          summary: "Pausing failed: the loop did not stop.",
          params: { command: "pause" },
          requestedAt: "2026-12-03T10:01:00Z",
        },
        {
          id: "a-ctl-2",
          action: "control_climb",
          status: "done",
          summary: "Paused.",
          params: { command: "pause" },
          requestedAt: "2026-12-03T10:02:00Z",
        },
      ],
    } as never);
    await waitFor(() => expect(document.body.textContent).not.toContain("Pausing failed"));
  });

  it("tells the agent what to leave behind when an evaluation, revision or start fails", () => {
    const guide = HILL_CLIMBER_GUIDE;
    expect(guide).toContain("## When an action fails");
    expect(guide).toMatch(/evaluate_climb`: restore the stage it had before/);
    expect(guide).toMatch(/revise_plan`: leave the plan and its revision unchanged/);
    expect(guide).toMatch(/start_climb`: if the loop was not started, leave stage `planned`/);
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

  it("leaves answers to the sessions that ask", () => {
    expect(HILL_CLIMBER_REVISION.actions?.map((action) => action.name)).not.toContain(
      "respond_to_task",
    );
    expect(HILL_CLIMBER_TASK_SCHEMA.properties).not.toHaveProperty("response");
    expect(HILL_CLIMBER_TASK_SCHEMA.properties).not.toHaveProperty("asked_at");
    expect(HILL_CLIMBER_TASK_SCHEMA.properties).not.toHaveProperty("options");
    expect(HILL_CLIMBER_REVISION.capabilities).toContain("sessions.read");
    const guide = HILL_CLIMBER_REVISION.guide ?? "";
    const waitingSection = guide.slice(
      guide.indexOf("## Waiting on the person"),
      guide.indexOf("## Running the climb"),
    );
    expect(waitingSection).toMatch(/asks them in that same session, never through the page/);
    expect(waitingSection).toMatch(
      /explicit approve-or-reject question before running it, whatever the session's permission mode/,
    );
    expect(waitingSection).toMatch(/a tool's own permission prompt is not the approval/);
    expect(waitingSection).toMatch(/re-read the task and the records it depends on before acting/);
    expect(waitingSection).toMatch(/AskUserQuestion/);
    expect(waitingSection).toMatch(/`session_id` to the asking session/);
    expect(waitingSection).toMatch(/Before Go, the space session asks pre-start questions itself/);
    expect(guide).toMatch(/worker that needs approval or an answer asks in its own session/);
    expect(guide).not.toMatch(/answer_id|asked_at|respond_to_task/);
    const start =
      HILL_CLIMBER_REVISION.actions?.find((item) => item.name === "start_climb")?.description ?? "";
    expect(start).toMatch(/explicit approval question before it runs/);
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
    expect(action("control_climb")).toMatch(/owner_space_id[^.]*differs[^.]*adopt/i);
    expect(guide).toMatch(/owner_space_id[^.]*differs[^.]*copied/i);
    expect(guide).toMatch(
      /omit `stall_timer_id` from the record without calling sys_timer_cancel/i,
    );
    expect(guide).toMatch(/never message the source's loop/i);
    expect(guide).toMatch(
      /repair copied tasks with `if_version`[^.]*clear their source `session_id`/i,
    );
    expect(guide).toMatch(/owner_session_id[^.]*owner_space_id[^.]*using `if_version`/i);
    expect(guide).toMatch(/`climbing`[^.]*`paused`[^.]*feedback[^.]*status_note/i);
    expect(guide).toMatch(/`running`[^.]*`todo`[^.]*note/i);
    expect(guide).toMatch(
      /`ship`[^.]*pull request or rollout[^.]*`blocked`[^.]*`ask`[^.]*this space's session asks/i,
    );
    expect(guide).toMatch(/same space[^.]*non-owner[^.]*refuse/i);
    expect(guide).not.toMatch(/relays? (?:them|it|the answer)/i);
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
    // A session that doesn't own the climb starts no loop and changes no state or timer.
    expect(actionText("control_climb")).toMatch(/owner_session_id/);
    expect(actionText("control_climb")).toMatch(/must not start[^.]*loop/i);
    expect(actionText("control_climb")).toMatch(
      /not this session's child[^.]*do not change state or cancel timers/,
    );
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

describe("hill climber page order and counts", () => {
  it.each([
    ["the climbing view", CLIMBING],
    ["the plan step", PLANNED],
  ])("tries the person's own idea before the agent's proposals in %s", async (_stage, climb) => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: climb },
      hypotheses: {
        h1: { climb_id: "c1", title: "Agent first", status: "proposed", source: "agent", order: 1 },
        h2: {
          climb_id: "c1",
          title: "Agent second",
          status: "proposed",
          source: "agent",
          order: 2,
        },
        h4: { climb_id: "c1", title: "Agent queued", status: "queued", source: "agent", order: 3 },
        h3: {
          climb_id: "c1",
          title: "Your idea",
          status: "proposed",
          source: "user",
          order: 1700000000000,
        },
      },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-omnigent-ref="hypotheses/h3"]')).not.toBeNull(),
    );
    const upNext = [...document.querySelectorAll('[data-omnigent-ref^="hypotheses/"]')].map(
      (element) => element.getAttribute("data-omnigent-ref"),
    );
    expect(upNext).toEqual(["hypotheses/h3", "hypotheses/h4", "hypotheses/h1", "hypotheses/h2"]);
  });

  it("counts open suggestions only and lists saved ones apart", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      suggestions: {
        g1: { ...SUGGESTION, status: "open" },
        g2: { ...SUGGESTION, title: "Restored suggestion", status: "saved" },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Saved · 1"));
    expect(document.body.textContent).toContain("Suggestions · 1");
    expect(document.querySelector('[data-omnigent-ref="suggestions/g2"]')).not.toBeNull();
  });

  it("lists saved suggestions apart from open ones once a target exists", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: PLANNED },
      suggestions: { g2: { ...SUGGESTION, title: "Restored suggestion", status: "saved" } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Saved (1)"));
    expect(document.body.textContent).toContain("Other suggestions from the scan (0)");
    expect(document.body.textContent).toContain("Restored suggestion");
  });

  it("drops the setup steps and the scan's suggestions once the climb runs", async () => {
    const { load, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, suggestions: { g1: SUGGESTION } });
    await waitFor(() => expect(button("Pause")).toBeDefined());
    expect(document.querySelector(".stepper")).toBeNull();
    expect(document.body.textContent).not.toContain("Other suggestions from the scan");
  });
});

describe("hill climber plan step ideas", () => {
  it("shows the proposed ideas before Go, and adds the person's idea there", async () => {
    const { load, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: PLANNED },
      hypotheses: {
        h1: {
          climb_id: "c1",
          title: "Batch run lookups",
          status: "proposed",
          source: "agent",
          order: 1,
        },
        h2: { climb_id: "c1", title: "Index runs", status: "proposed", source: "agent", order: 2 },
      },
    });

    await waitFor(() => expect(document.body.textContent).toContain("Batch run lookups"));
    expect(document.body.textContent).toContain("Index runs");
    expect(button("Go: start climbing")).toBeDefined();
    expect(document.querySelector('[data-omnigent-ref="hypotheses/h1"]')).not.toBeNull();

    typeInto("#hyp-new", "Stream the JSON instead");
    button("Add")?.click();
    await waitFor(() =>
      expect(writes.filter((write) => write.collection === "hypotheses")).toHaveLength(1),
    );
    expect(writes.find((write) => write.collection === "hypotheses")).toMatchObject({
      op: "create",
      value: {
        climb_id: "c1",
        title: "Stream the JSON instead",
        status: "proposed",
        source: "user",
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Stream the JSON instead"));
    expect(document.querySelector("#hyp-new")).toHaveProperty("value", "");
  });

  it("keeps the person's ideas when the plan is revised, and says so in the revision action", () => {
    const revise = HILL_CLIMBER_REVISION.actions?.find((action) => action.name === "revise_plan");
    expect(revise?.description).toMatch(/keeping every `user` idea/);
    expect(HILL_CLIMBER_GUIDE).toMatch(
      /3\. `planned`: the page shows the plan with the proposed hypotheses/,
    );
  });
});
