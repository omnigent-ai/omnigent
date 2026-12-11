import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  KPI_KEEPER_CHANGES_COLLECTION,
  KPI_KEEPER_CHANGE_SCHEMA,
  KPI_KEEPER_GUIDE,
  KPI_KEEPER_HTML,
  KPI_KEEPER_REVISION,
  KPI_KEEPER_TASK_SCHEMA,
  KPI_KEEPER_WATCH_SCHEMA,
} from "./kpiKeeperTemplate";
import { spaceTemplate } from "./spaceTemplates";
import {
  SERVER_SCHEMA_KEYWORDS,
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  type TemplateListener,
  type TemplateDoc,
} from "./templateTestKit";
import { SPACE_INTERACTION_HELPERS, SPACE_KIT_HELPERS, SPACE_SERVICE_LIMITS } from "./templateKit";

const COLLECTIONS = ["watches", "suggestions", "changes", "tasks", "series"] as const;
type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;
interface WriteOptions {
  ifVersion?: string;
  idempotencyKey?: string;
}

const SUGGESTION = {
  title: "Checkout error rate (rolling 1 day)",
  status: "open",
  description: "Sessions keep chasing checkout failures; the objective is 1.5% with a 0.3% band.",
  metric: { name: "Error rate", unit: "%", direction: "lower" },
  evidence: [{ session_id: "s1", title: "Debug checkout failures", note: "Rate reached 2.4%" }],
};

const PLANNED = {
  title: "Checkout error rate (rolling 1 day)",
  stage: "planned",
  source: "user",
  metric: { name: "Error rate", unit: "%", direction: "lower", target: 1.5, tolerance: 0.3 },
  feasibility: { verdict: "feasible", clear_metric: "yes" },
  plan: {
    revision: 1,
    summary: "Read the daily error rate and investigate any day outside 1.2–1.8%.",
    interval_s: 86400,
  },
};

const WATCHING = {
  ...PLANNED,
  stage: "watching",
  status_note: "Last pass ran 2 h ago.",
};

const SERIES = {
  watch_id: "w1",
  name: "Error rate",
  unit: "%",
  direction: "lower",
  target: 1.5,
  tolerance: 0.3,
  points: [
    { at: "2026-11-30T10:00:00Z", value: 1.4, label: "Daily pass", env: "prod" },
    { at: "2026-12-01T10:00:00Z", value: 2.4, label: "Daily pass", env: "prod" },
  ],
};

const NEW_CHANGE = {
  watch_id: "w1",
  title: "Error rate reached 2.4%, above the 1.8% band edge",
  status: "new",
  detected_at: "2026-12-01T10:05:00Z",
  value: 2.4,
  previous: 1.4,
  delta: 1.0,
  causes: [
    {
      kind: "deploy",
      title: "Checkout service deploy",
      evidence: "Deploy finished 5 hours before",
    },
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

function startKeeper({
  preview = false,
  refuseRequests = false,
  request,
  htmlOverride,
  createHook,
  replaceHook,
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
  /** Reads of the watch that fail next, to exercise the confirming read. */
  const failingReads = { count: 0 };
  const deletions: { collection: string; id: string }[] = [];
  const deleteOptions: (WriteOptions | undefined)[] = [];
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
      get: (id: string) => {
        if (name === "watches" && failingReads.count > 0) {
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
        return result;
      },
    };
  };
  const watchOptions: { actionIds?: string[]; intervalMs?: number }[] = [];
  let actionListener: TemplateListener | null = null;
  /** Each request, with how many records the page had written before it. */
  const requests: { action: string; params: unknown; writesBefore: number }[] = [];
  /** Omnigent's report of the sessions waiting for the viewer, and each Answer it was asked for. */
  const pendingInput = {
    listener: null as
      ((items: { sessionId: string }[], change: { answeredSessionIds: string[] }) => void) | null,
    shown: [] as { sessionId: string; anchor: Element }[],
    report: (sessionIds: string[], answeredSessionIds: string[] = []) =>
      pendingInput.listener?.(
        sessionIds.map((sessionId) => ({ sessionId })),
        { answeredSessionIds },
      ),
  };
  const client = {
    context: {
      app: { id: "app1", name: "KPI keeper" },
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
      ) => {
        pendingInput.listener = listener;
        return () => undefined;
      },
      showPendingInput: (sessionId: string, options: { anchor: Element }) => {
        pendingInput.shown.push({ sessionId, anchor: options.anchor });
        return Promise.resolve({ answered: true });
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
        return {
          dispose: () => undefined,
          refresh: () => undefined,
        };
      },
    },
  };
  bootTemplatePage(htmlOverride ?? KPI_KEEPER_HTML, client);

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
  /** Delivers raw action progress, so a test can finish only some requests. */
  const deliverActions = (
    items: { id: string; action: string; status: string; summary?: string; params?: unknown }[],
  ) => actionListener?.({ status: "live", items } as never);
  return {
    failReads: (count: number) => {
      failingReads.count = count;
    },
    pendingInput,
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
    finishActions,
    deliverActions,
    ready: () => COLLECTIONS.every((name) => listeners[name] !== undefined),
  };
}

const button = (label: string) =>
  [...document.querySelectorAll("button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  ) as HTMLButtonElement | undefined;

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

describe("kpi keeper template", () => {
  it("asks which KPI to watch, writes nothing, and scans sessions when asked", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() =>
      expect(document.body.textContent).toContain("Which KPI should be watched?"),
    );
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(writes).toHaveLength(0);
    button("Scan recent sessions")?.click();
    expect(requests).toEqual([{ action: "scan_kpis", params: {}, writesBefore: 0 }]);
  });

  it("watches a picked suggestion: creates the one watch, then requests its evaluation", async () => {
    const attempts: { value: unknown; key: string | undefined }[] = [];
    let saved: TemplateDoc | undefined;
    const htmlOverride = KPI_KEEPER_HTML.replace(
      "const nowIso = () => new Date().toISOString();",
      "let testClock = 0; const nowIso = () => new Date(1700000000000 + testClock++ * 1000).toISOString();",
    );
    const { load, writes, requests, ready } = startKeeper({
      htmlOverride,
      createHook: async (name, value, options, create) => {
        if (name !== "watches") return create(value, options);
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

    await waitFor(() => expect(button("Watch this")).toBeDefined());
    button("Watch this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(attempts).toHaveLength(2);
    expect(attempts[0].key).toBeTruthy();
    expect(attempts[1]).toEqual(attempts[0]);
    expect(writes[0]).toMatchObject({
      collection: "watches",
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
        action: "evaluate_watch",
        params: { watch_id: writes[0].id, request_id: expect.any(String) },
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

  it("retires a lost watch create once its record is observed and permits a fresh one", async () => {
    const attempts: { id?: string; key?: string; title: string }[] = [];
    let committed: TemplateDoc | undefined;
    const { load, listeners, requests, ready } = startKeeper({
      createHook: async (name, value, options, create) => {
        if (name !== "watches") return create(value, options);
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
    await waitFor(() => expect(button("Watch this")).toBeDefined());
    button("Watch this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(committed).toBeDefined();
    listeners.watches?.({ status: "live", items: [committed!], nextCursor: null } as never);
    await waitFor(() => expect(button("Pick a different KPI")).toBeDefined());
    button("Pick a different KPI")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(document.querySelector("#own-title")).not.toBeNull());
    typeInto("#own-title", "A fresh KPI");
    expect(button("Watch this KPI")?.disabled).toBe(false);
    expect(attempts[0].id).toBe(attempts[0].key);
    expect(attempts[0].id).toBeTruthy();
    button("Watch this KPI")?.click();
    await waitFor(() => expect(attempts).toHaveLength(2));
    expect(attempts[1].title).toBe("A fresh KPI");
    expect(attempts[1].key).not.toBe(attempts[0].key);
    expect(attempts[1].id).not.toBe(attempts[0].id);
    await waitFor(() => expect(requests).toHaveLength(1));
  });

  it("sends Go before it saves the Go note", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: PLANNED } });

    await waitFor(() => expect(button("Go: start watching")).toBeDefined());
    expect(document.querySelectorAll("form")).toHaveLength(0);
    button("Go: start watching")?.click();

    expect(requests).toEqual([
      {
        action: "start_watch",
        params: { watch_id: "w1", plan_revision: 1, request_id: expect.any(String) },
        writesBefore: 0,
      },
    ]);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "watches",
      op: "replace",
      value: { feedback: [{ kind: "go", text: "Go", by: "viewer@example.com" }] },
    });
  });

  it("saves nothing when the host refuses a request, and asks for a fresh click", async () => {
    const { load, writes, requests, deletions, ready } = startKeeper({ refuseRequests: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: PLANNED } });

    await waitFor(() => expect(button("Go: start watching")).toBeDefined());
    button("Go: start watching")?.click();

    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "That needs a fresh click. Press the button again.",
      ),
    );
    expect(requests).toHaveLength(1);
    expect(writes).toHaveLength(0);
    expect(button("Pick a different KPI")?.disabled).toBe(false);
    button("Pick a different KPI")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(deletions).toHaveLength(1));
  });

  it("revises the plan with the person's feedback and does not save a repeat of it", async () => {
    const { load, writes, requests, finishActions, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: PLANNED } });

    await waitFor(() => expect(document.querySelector("#fb-plan")).not.toBeNull());
    typeInto("#fb-plan", "Repeat every 6 hours instead");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    finishActions();
    await waitFor(() => expect(button("Revise plan with feedback")?.disabled).toBe(false));
    typeInto("#fb-plan", "Repeat every 6 hours instead");
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect((requests[0].params as { request_id: string }).request_id).not.toBe(
      (requests[1].params as { request_id: string }).request_id,
    );
    for (const request of requests) {
      expect(request.action).toBe("revise_plan");
      expect(request.params).toMatchObject({
        feedback: "Repeat every 6 hours instead",
        watch_id: "w1",
        plan_revision: 1,
      });
    }
    // The second, identical note was not appended.
    expect(writes).toHaveLength(1);
  });

  it("does not send an oversized feedback draft", async () => {
    const { load, requests, writes, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: PLANNED } });
    await waitFor(() => expect(button("Revise plan with feedback")).toBeDefined());
    const draft = "a".repeat(4001);
    typeInto("#fb-plan", draft);
    button("Revise plan with feedback")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("This is too long to send"));
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#fb-plan") as HTMLTextAreaElement).value).toHaveLength(4001);
  });

  it("requests an investigation from a new change, without writing first", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING }, changes: { r1: NEW_CHANGE } });
    await waitFor(() => expect(button("Investigate")).toBeDefined());
    // A running watch is past its setup, so its steps are not drawn.
    expect(document.querySelector(".stepper")).toBeNull();
    button("Investigate")?.click();
    expect(requests).toEqual([
      { action: "investigate_change", params: { change_id: "r1" }, writesBefore: 0 },
    ]);
    expect(writes).toHaveLength(0);
  });

  it("writes ignore and dismiss straight to the change record", async () => {
    let releaseDismiss!: () => void;
    const dismissGate = new Promise<void>((resolve) => {
      releaseDismiss = resolve;
    });
    const { load, writes, requests, failing, ready, deliverActions } = startKeeper({
      replaceHook: async (name, id, value, replace, options) => {
        if (
          name === "changes" &&
          id === "r2" &&
          (value as { status?: string }).status === "dismissed"
        ) {
          await dismissGate;
        }
        return replace(id, value, options);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      changes: {
        r1: NEW_CHANGE,
        r2: { ...NEW_CHANGE, title: "Error rate dipped below the band", delta: -0.4, value: 0.9 },
      },
      tasks: {
        t2: {
          watch_id: "w1",
          change_id: "r2",
          title: "How should the dip be triaged?",
          kind: "investigate",
          status: "needs_input",
          ask: "Investigate the dip, a known cause, or ignore it?",
        },
      },
    });
    await waitFor(() => expect(button("Ignore")).toBeDefined());
    // Two investigations requested in a row: each change stays guarded by its own
    // pending action, including after the receipt but before completion.
    button("Investigate")?.click();
    await waitFor(() => expect(requests).toHaveLength(1));
    // Let the receipt's render mark the first button busy, so the second click
    // targets the other change's control.
    await waitFor(() => expect(button("Investigate")?.textContent?.trim()).toBe("Investigate"));
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });
    button("Investigate")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    await waitFor(() => expect(button("Ignore")?.disabled).toBe(true));
    // Guards are per change: the first change's completion must not unlock the second.
    const changeButton = (changeId: string, label: string) =>
      [...document.querySelectorAll(`[data-omnigent-ref="changes/${changeId}"] button`)].find(
        (candidate) => candidate.textContent?.trim() === label,
      ) as HTMLButtonElement | undefined;
    const expectDisabled = (changeId: string, label: string, disabled: boolean) =>
      expect(changeButton(changeId, label)?.disabled, changeId + "/" + label).toBe(disabled);
    await waitFor(() => expectDisabled("r2", "Ignore", true));
    expectDisabled("r1", "Ignore", true);
    expectDisabled("r1", "Dismiss", true);
    expectDisabled("r2", "Dismiss", true);
    deliverActions([{ id: "a1", action: "investigate_change", status: "done" }]);
    await waitFor(() => expect(button("Ignore")?.disabled).toBe(false));
    expect((requests[1].params as { change_id?: string }).change_id).toBe("r2");
    expectDisabled("r1", "Dismiss", false);
    expectDisabled("r2", "Ignore", true);
    expectDisabled("r2", "Dismiss", true);
    deliverActions([{ id: "a2", action: "investigate_change", status: "done" }]);
    await waitFor(() => expectDisabled("r2", "Dismiss", false));
    expectDisabled("r1", "Ignore", false);
    // The first triage write fails; Retry appears while nothing has been written, and
    // the retry re-checks that the change is still untriaged before writing.
    failing.changes = 1;
    button("Ignore")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(writes).toHaveLength(0);
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "changes",
      id: "r1",
      value: { status: "ignored" },
    });
    expect(requests).toHaveLength(2); // only the two investigations were requested
    // Dismissing withdraws the change's open questions, after a confirmation that
    // says so; while its write is in flight the sibling control is locked.
    const dismissCount = 1;
    await waitFor(() => expect(changeButton("r2", "Dismiss")).toBeDefined());
    changeButton("r2", "Dismiss")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Dismiss this change? This also withdraws its " +
          (dismissCount === 1 ? "1 open question" : dismissCount + " open questions") +
          " and approvals.",
      ),
    );
    expect(requests).toHaveLength(2); // opening the confirmation sends nothing
    button("Dismiss")?.click();
    await waitFor(() => expect(changeButton("r2", "Saving…")).toBeDefined());
    expect(changeButton("r2", "Investigate")?.disabled).toBe(true);
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(writes).toHaveLength(1); // the gated dismissal write is still pending
    releaseDismiss();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toMatchObject({
      collection: "changes",
      id: "r2",
      value: { status: "dismissed" },
    });
  });

  it("withdraws a triaged change's open questions and approvals", async () => {
    const { load, writes, requests, pendingInput, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      changes: { r1: NEW_CHANGE },
      tasks: {
        t1: {
          watch_id: "w1",
          change_id: "r1",
          title: "How should this change be triaged?",
          kind: "investigate",
          status: "needs_input",
          ask: "Investigate this change, a known cause, or ignore it?",
          session_id: "loop1",
        },
        t2: {
          watch_id: "w1",
          change_id: "r1",
          title: "Roll back the checkout deploy",
          kind: "rollback",
          status: "needs_approval",
          ask: "Roll back yesterday's deploy?",
          session_id: "loop1",
        },
      },
    });
    await waitFor(() => expect(button("Dismiss")).toBeDefined());
    button("Show what to answer")?.click();
    pendingInput.report(["loop1"]);
    await waitFor(() => expect(document.querySelectorAll('[id^="answer-"]')).toHaveLength(2));
    expect(button("Investigate")).toBeDefined();
    // The confirmation says what the dismissal withdraws; the count is informational.
    button("Dismiss")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Dismiss this change? This also withdraws its 2 open questions and approvals.",
      ),
    );
    expect(requests).toHaveLength(0); // opening the confirmation sends nothing
    button("Dismiss")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "changes",
      id: "r1",
      value: { status: "dismissed" },
    });
    // Both tasks leave Waiting on you with the change, so neither offers Answer.
    await waitFor(() =>
      expect(document.querySelector('section[aria-label="Waiting on you"]')).toBeNull(),
    );
    expect(document.querySelectorAll('[id^="answer-"]')).toHaveLength(0);
    expect(button("Investigate")).toBeUndefined();
    expect(requests).toHaveLength(0);
  });

  it("offers no triage controls on an investigating change", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      changes: { r1: { ...NEW_CHANGE, status: "investigating", session_id: "s-inv" } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Investigating"));
    expect(button("Investigate")).toBeUndefined();
    expect(button("Ignore")).toBeUndefined();
    expect(document.body.textContent).toContain("An investigation session is running");
    expect(button("Open investigation")).toBeDefined();
  });

  it("requests one pass now from the watch controls", async () => {
    const { load, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING } });
    await waitFor(() => expect(button("Measure now")).toBeDefined());
    button("Measure now")?.click();
    expect(requests).toEqual([{ action: "measure_now", params: {}, writesBefore: 0 }]);
    // A running watch shows no planning controls, so the page never sends these after Go.
    expect(button("Check workability")).toBeUndefined();
    expect(button("Revise plan with feedback")).toBeUndefined();
    expect(button("Go: start watching")).toBeUndefined();
  });

  it("puts a discarded KPI's suggestion back on the list", async () => {
    const { load, writes, requests, deletions, deleteOptions, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: PLANNED },
      suggestions: { g1: { ...SUGGESTION, status: "picked" } },
    });

    await waitFor(() => expect(button("Pick a different KPI")).toBeDefined());
    button("Pick a different KPI")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(deletions).toHaveLength(1));
    expect(deleteOptions).toEqual([{ ifVersion: "v1" }]);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "saved" },
    });
    await waitFor(() =>
      expect(document.body.textContent).toContain("Which KPI should be watched?"),
    );
    // The restored suggestion reappears in the picker and can be selected again.
    await waitFor(() => {
      const card = document.querySelector('[data-omnigent-ref="suggestions/g1"]');
      expect(card?.textContent).toContain("Saved");
      expect(card?.textContent).toContain(SUGGESTION.title);
    });
    const again = [
      ...document.querySelectorAll('[data-omnigent-ref="suggestions/g1"] button'),
    ].find((candidate) => candidate.textContent?.trim() === "Watch this") as HTMLButtonElement;
    expect(again.disabled).toBe(false);
    again.click();
    await waitFor(() =>
      expect(requests).toEqual([
        {
          action: "evaluate_watch",
          params: { watch_id: writes[1].id, request_id: expect.any(String) },
          writesBefore: 2,
        },
      ]),
    );
    expect(writes[1]).toMatchObject({
      collection: "watches",
      op: "create",
      value: { title: SUGGESTION.title, stage: "new", source: "suggested" },
    });
    expect(writes[2]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "picked" },
    });
  });

  it.each([
    {
      name: "Pause",
      stage: "watching",
      copied: false,
      clicks: ["Pause"],
      params: { command: "pause" },
    },
    {
      name: "Pause on a copied watch",
      stage: "watching",
      copied: true,
      clicks: ["Pause"],
      params: { command: "pause" },
    },
    {
      name: "Resume",
      stage: "paused",
      copied: false,
      clicks: ["Resume"],
      params: { command: "resume" },
    },
    {
      name: "Resume a copied watch",
      stage: "watching",
      copied: true,
      clicks: ["Resume"],
      params: { command: "resume" },
    },
    {
      name: "Stop after its confirmation",
      stage: "watching",
      copied: false,
      clicks: ["Stop", "Stop"],
      params: { command: "stop" },
    },
    {
      name: "Watch again",
      stage: "done",
      copied: false,
      clicks: ["Watch again"],
      params: { command: "resume" },
    },
    {
      name: "Check again",
      stage: "not_feasible",
      copied: false,
      clicks: ["Check again"],
      action: "evaluate_watch",
      params: { watch_id: "w1", request_id: expect.any(String) },
    },
  ])(
    "requests $name from the watch controls",
    async ({ stage, copied, clicks, params, action }) => {
      const { load, requests, ready } = startKeeper();
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        watches: {
          w1: copied
            ? { ...WATCHING, stage, owner_space_id: "source-space" }
            : { ...WATCHING, stage },
        },
      });
      await waitFor(() => expect(button(clicks[0])).toBeDefined());
      button(clicks[0])?.click();
      if (clicks.length > 1) {
        // The first click only opened the confirmation, which sends no request.
        await waitFor(() =>
          expect(document.body.textContent).toContain("Stop the watch and wrap up?"),
        );
        expect(requests).toHaveLength(0);
        button(clicks[1])?.click();
      }
      await waitFor(() => expect(requests).toHaveLength(1));
      expect(requests).toEqual([
        {
          action: action ?? "control_watch",
          params,
          writesBefore: 0,
        },
      ]);
    },
  );

  it("keeps its steady-state polling within the space bridge's request budget", () => {
    // Steady-state configuration guard, not a strict rolling-window maximum: it leaves
    // out the immediate poll when a tracked watch is recreated and bursts that cross a
    // minute boundary. Counts every collection's first-page poll, each continuation
    // walk's extra pages, and the action-progress watches.
    const minute = 60000;
    const poll = /const POLL_INTERVAL_MS = \{([^}]*)\}/.exec(KPI_KEEPER_HTML)?.[1] ?? "";
    const intervals = Object.fromEntries(
      [...poll.matchAll(/(\w+): (\d+)/g)].map((match) => [match[1], Number(match[2])]),
    );
    expect(Object.keys(intervals).sort()).toEqual([...COLLECTIONS].sort());
    const walkEveryMs = Number(/const WALK_EVERY_MS = (\d+)/.exec(KPI_KEEPER_HTML)?.[1]);
    expect(KPI_KEEPER_HTML).toContain("walkEveryMs: WALK_EVERY_MS");
    const extraPages = Number(/var MAX_EXTRA_PAGES = (\d+)/.exec(SPACE_KIT_HELPERS)?.[1]);
    const firstPages = Object.values(intervals).reduce((sum, ms) => sum + minute / ms, 0);
    const walks = Object.keys(intervals).length * (minute / walkEveryMs) * extraPages;
    // Action progress: one general watch plus tracked batches of at most 20 IDs each.
    // The server caps a space at 10 open actions, so one batch is the worst case. Take
    // the fastest interval the kit declares for any progress watch, so a quicker
    // general watch cannot be missed.
    const progressInterval = Math.min(
      ...[...SPACE_INTERACTION_HELPERS.matchAll(/intervalMs: (\d+)/g)].map((match) =>
        Number(match[1]),
      ),
    );
    const progress = (1 + Math.ceil(10 / 20)) * (minute / progressInterval);
    expect(Math.round(firstPages + walks + progress)).toBeLessThanOrEqual(180);
    // The watched KPI itself keeps the fastest first-page poll.
    expect(intervals.watches).toBe(Math.min(...Object.values(intervals)));
  });

  it("offers investigation only on a running, owned watch", async () => {
    const { load, listeners, ready, collection } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: { ...WATCHING, stage: "paused" } }, changes: { r1: NEW_CHANGE } });
    await waitFor(() => expect(button("Investigate")).toBeDefined());
    expect(button("Investigate")?.disabled).toBe(true);
    expect(document.body.textContent).toContain("Resume the watch to investigate.");
    const paused = await collection("watches").replace("w1", WATCHING);
    listeners.watches?.({ status: "live", items: [paused], nextCursor: null } as never);
    await waitFor(() => expect(button("Investigate")?.disabled).toBe(false));
    const copied = await collection("watches").replace("w1", {
      ...WATCHING,
      owner_space_id: "source-space",
    });
    listeners.watches?.({ status: "live", items: [copied], nextCursor: null } as never);
    await waitFor(() => expect(button("Investigate")?.disabled).toBe(true));
    expect(document.body.textContent).toContain("Resume the watch to investigate.");
  });

  it("shows an example watch in a template preview, with its controls off", async () => {
    const { load, writes, ready } = startKeeper({ preview: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("Example watch."));
    expect(document.body.textContent).toContain("Error rate reached 2.4%");
    expect(document.body.textContent).toContain("Waiting on you (2)");
    expect(document.body.textContent).toContain(
      "Proposed next step: Roll back while a fix is prepared?",
    );
    expect(document.querySelector('[aria-label="Waiting on you"]')?.textContent).toContain(
      "Awaiting response",
    );
    // No Answer: an example has no session to show.
    expect(document.querySelectorAll('[id^="answer-"]')).toHaveLength(0);
    expect(button("Pause")?.disabled).toBe(true);
    expect(button("Measure now")?.disabled).toBe(true);
    // The example's spike is already being investigated, so triage is off for it.
    expect(button("Investigate")).toBeUndefined();
    expect(button("Ignore")).toBeUndefined();
    expect(document.body.textContent).toContain("An investigation session is running");
    expect(writes).toHaveLength(0);
  });

  it("draws bounded ticks for constant readings", async () => {
    {
      const value = 60;
      const { load, ready } = startKeeper();
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        watches: { w1: WATCHING },
        series: {
          s1: {
            ...SERIES,
            target: value,
            tolerance: 0,
            points: [
              { at: "2026-11-30T10:00:00Z", value },
              { at: "2026-12-01T10:00:00Z", value },
            ],
          },
        },
      });
      await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
      const chart = document.querySelector("[data-chart] svg") as SVGElement;
      expect(chart.innerHTML).not.toMatch(/NaN|Infinity/);
      expect(chart.textContent).toContain("Target");
      expect(chart.textContent).toContain("Threshold");
      // With no tolerance the target and both edges coincide; their labels still stay 26 px apart.
      const labelY = [...chart.querySelectorAll("text")]
        .filter((node) => ["Target", "Threshold"].includes(node.textContent ?? ""))
        .map((node) => Number(node.getAttribute("y")))
        .sort((a, b) => a - b);
      expect(labelY).toHaveLength(3);
      for (let i = 1; i < labelY.length; i++)
        expect(labelY[i] - labelY[i - 1]).toBeGreaterThanOrEqual(26);
      const legend = document.querySelector(".legend");
      expect(legend?.textContent).toContain("Target (objective)");
      expect(legend?.textContent).toContain("Threshold (band edge)");
      expect(legend?.textContent).not.toContain("Objective");
    }
  });
});

describe("kpi keeper band and chart", () => {
  // A reading on either edge of the normal band is inside it. 1.5 ± 0.3 has edges that binary
  // floating point cannot represent exactly, so the check must not depend on that rounding.
  it.each([
    [1.2, false],
    [1.8, false],
    [1.85, true],
    [1.15, true],
  ])(
    "treats a latest pass of %s against 1.5 ± 0.3 as outside the band: %s",
    async (value, outside) => {
      const { load, ready } = startKeeper();
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        watches: { w1: WATCHING },
        series: {
          s1: {
            ...SERIES,
            points: [
              { at: "2026-11-30T10:00:00Z", value: 1.4 },
              { at: "2026-12-01T10:00:00Z", value },
            ],
          },
        },
      });
      await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
      expect(document.body.textContent?.includes("Latest is outside the band")).toBe(outside);
    },
  );

  it("treats a reading on a large-magnitude band edge as inside", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: 100000.1,
          tolerance: 0.1,
          points: [{ at: "2026-12-01T10:00:00Z", value: 100000 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    expect(document.body.textContent).not.toContain("Latest is outside the band");
  });

  it("keeps non-finite band edges out of a chart whose arithmetic overflows", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: 1e308,
          tolerance: 1e308,
          points: [{ at: "2026-12-01T10:00:00Z", value: 1e308 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    expect(document.querySelector("[data-chart] svg")?.innerHTML).not.toMatch(/NaN|Infinity/);
    // The finite lower edge is drawn, so the legend still names the band edge.
    expect(document.querySelector(".legend")?.textContent).toContain("Threshold (band edge)");
  });

  it("classifies a reading against an extreme band without overflow", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: Number.MAX_VALUE,
          tolerance: Number.MAX_VALUE,
          points: [{ at: "2026-12-01T10:00:00Z", value: -Number.MAX_VALUE }],
        },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Latest"));
    // The band runs from 0 to 2 × MAX_VALUE, so a reading of -MAX_VALUE is outside it.
    expect(document.body.textContent).toContain("Latest is outside the band");
  });

  it("treats a reading on a subnormal band edge as inside", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    const target = (2 ** 49 + 1) * Number.MIN_VALUE;
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target,
          tolerance: 2 * Number.MIN_VALUE,
          points: [{ at: "2026-12-01T10:00:00Z", value: target + 2 * Number.MIN_VALUE }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    expect(document.body.textContent).not.toContain("Latest is outside the band");
  });

  it("keeps integer readings beyond the zero-width band's float slack outside it", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: 3e15,
          tolerance: 2,
          points: [{ at: "2026-12-01T10:00:00Z", value: 3e15 + 3 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    expect(document.body.textContent).toContain("Latest is outside the band");
  });

  it("keeps an integer exactly on an integer band edge inside", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: 3e15,
          tolerance: 2,
          points: [{ at: "2026-12-01T10:00:00Z", value: 3e15 + 2 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    expect(document.body.textContent).not.toContain("Latest is outside the band");
  });

  it("keeps a zero-width integer band exact below 2^52", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: 1e15,
          tolerance: 0,
          points: [{ at: "2026-12-01T10:00:00Z", value: 1e15 + 1 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    // One unit off a zero-width band is outside it, even at 10^15.
    expect(document.body.textContent).toContain("Latest is outside the band");
  });

  it("keeps reference labels inside the chart when they sit at its top edge", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      series: {
        s1: {
          ...SERIES,
          target: 100,
          tolerance: 0.1,
          points: [
            { at: "2026-11-30T10:00:00Z", value: 0 },
            { at: "2026-12-01T10:00:00Z", value: 100 },
          ],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    const svg = document.querySelector("[data-chart] svg") as SVGSVGElement;
    const labels = [...svg.querySelectorAll("text")].filter((node) =>
      ["Target", "Threshold"].includes(node.textContent ?? ""),
    );
    expect(labels).toHaveLength(3);
    for (const label of labels) {
      const y = Number(label.getAttribute("y"));
      expect(y).toBeGreaterThanOrEqual(10);
      expect(y).toBeLessThanOrEqual(246);
    }
  });

  it("draws both edges of a two-sided band, not only the upper one", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING }, series: { s1: SERIES } });
    await waitFor(() => expect(document.querySelector("[data-chart] svg")).not.toBeNull());
    const svg = document.querySelector("[data-chart] svg") as SVGSVGElement;
    // The objective and both band edges are dashed reference lines.
    const references = [...svg.querySelectorAll('line[stroke-dasharray="1 3"]')];
    expect(references).toHaveLength(3);
    const labels = [...svg.querySelectorAll("text")].map((node) => node.textContent);
    expect(labels.filter((label) => label === "Threshold")).toHaveLength(2);
  });

  it("does not print null in the tooltip for a pass without a note", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING }, series: { s1: SERIES } });
    await waitFor(() => expect(document.querySelector("[data-chart] .hit")).not.toBeNull());
    const hit = document.querySelector("[data-chart] .hit") as SVGRectElement;
    hit.dispatchEvent(new MouseEvent("mousemove", { bubbles: true, clientX: 0, clientY: 0 }));
    const tip = document.querySelector("[data-chart] .tooltip");
    expect(tip?.textContent).toContain("1.4");
    expect(tip?.textContent).not.toContain("null");
  });
});

describe("kpi keeper stale request messages", () => {
  it("keeps an uncertain Go request's message after the watch moves on, with its retry disabled", async () => {
    const page = startKeeper({
      request: () =>
        Promise.reject(Object.assign(new Error("timeout"), { operationId: "go-operation" })),
    });
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: PLANNED } });
    await waitFor(() => expect(button("Go: start watching")).toBeDefined());
    button("Go: start watching")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("The request may have been accepted."),
    );

    const doc = await page.collection("watches").get("w1");
    page.listeners.watches?.({
      status: "live",
      items: [{ ...doc!, version: "v2", value: WATCHING }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(button("Pause")).toBeDefined());
    expect(document.body.textContent).toContain("The request may have been accepted.");
    expect(document.body.textContent).toContain("The watch has moved past this step.");
    expect(button("Retry")?.disabled).toBe(true);
  });

  it("clears a pre-start request error once the watch has moved past that step", async () => {
    const page = startKeeper({ refuseRequests: true });
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: PLANNED } });
    await waitFor(() => expect(button("Go: start watching")).toBeDefined());
    button("Go: start watching")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "That needs a fresh click. Press the button again.",
      ),
    );

    // The watch starts running; the Go error no longer applies to it.
    const doc = await page.collection("watches").get("w1");
    page.listeners.watches?.({
      status: "live",
      items: [{ ...doc!, version: "v2", value: WATCHING }],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(button("Pause")).toBeDefined());
    expect(document.body.textContent).not.toContain("That needs a fresh click");
  });
});

describe("kpi keeper failed checks", () => {
  const CHECKING = { ...PLANNED, stage: "evaluating" };
  const FAILED_CHECK = {
    id: "a-eval",
    action: "evaluate_watch",
    status: "failed",
    summary: "The dashboard panel was unreadable.",
    params: { watch_id: "w1" },
  };

  it("shows a failed check and offers Check again, not discard, when the page did not send it", async () => {
    const page = startKeeper();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: CHECKING } });
    page.deliverActions([FAILED_CHECK]);
    await waitFor(() =>
      expect(document.body.textContent).toContain("The dashboard panel was unreadable."),
    );
    expect(document.body.textContent).toContain("Ended: failed");
    await waitFor(() => expect(button("Check again")).toBeDefined());
    expect(document.body.textContent).not.toContain("The agent is checking");
    expect(button("Pick a different KPI")).toBeUndefined();
    expect(page.requests).toHaveLength(0);
  });

  it("waits for the check's status before offering Check again or a different KPI", async () => {
    const page = startKeeper();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: CHECKING } });
    await waitFor(() =>
      expect(document.body.textContent).toContain("The agent is checking this KPI"),
    );
    expect(button("Check again")).toBeUndefined();
    expect(button("Pick a different KPI")).toBeUndefined();
    expect(page.requests).toHaveLength(0);
  });

  it("shows a saved verdict instead of offering Check again when the check finishes before the watch updates", async () => {
    const page = startKeeper();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: CHECKING } });
    // The verdict is saved, but this page has not received the record yet.
    await page.collection("watches").replace("w1", PLANNED);
    page.deliverActions([{ ...FAILED_CHECK, status: "done", summary: "Plan drafted." }]);
    await waitFor(() => expect(button("Go: start watching")).toBeDefined());
    expect(button("Check again")).toBeUndefined();
    expect(document.body.textContent).not.toContain("did not finish");
    expect(page.requests).toHaveLength(0);
  });

  it("keeps Check again unavailable until the confirming read succeeds", async () => {
    const page = startKeeper();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: CHECKING } });
    page.failReads(1);
    page.deliverActions([FAILED_CHECK]);
    await waitFor(() =>
      expect(document.body.textContent).toContain("The dashboard panel was unreadable."),
    );
    expect(button("Check again")).toBeUndefined();
    await waitFor(() => expect(button("Check again")).toBeDefined(), { timeout: 4000 });
    expect(page.requests).toHaveLength(0);
  });

  it("Check again asks for a fresh check of the same KPI", async () => {
    const page = startKeeper();
    await waitFor(() => expect(page.ready()).toBe(true));
    await page.load({ watches: { w1: CHECKING } });
    page.deliverActions([FAILED_CHECK]);
    await waitFor(() => expect(button("Check again")).toBeDefined());
    typeInto("#ctx-eval", "Use the dashboard panel");
    button("Check again")?.click();
    await waitFor(() => expect(page.requests).toHaveLength(1));
    expect(page.requests[0].action).toBe("evaluate_watch");
    expect(page.requests[0].params).toMatchObject({
      watch_id: "w1",
      context: "Use the dashboard panel",
    });
  });

  it("tells the agent what to leave behind when a check, revision or start fails", () => {
    const guide = KPI_KEEPER_GUIDE;
    expect(guide).toContain("## When an action fails");
    expect(guide).toMatch(/evaluate_watch`: restore the stage it had before/);
    expect(guide).toMatch(/revise_plan`: leave the plan and its revision unchanged/);
    expect(guide).toMatch(/start_watch`: if the loop was not started, leave stage `planned`/);
  });
});

describe("kpi keeper revision", () => {
  it("registers in the template gallery", () => {
    expect(spaceTemplate("kpi-keeper")?.revision).toBe(KPI_KEEPER_REVISION);
    expect(spaceTemplate("kpi-keeper")?.name).toBe("KPI keeper");
  });

  it("uses only schema keywords the server accepts", () => {
    const schemas = [
      ...Object.values(KPI_KEEPER_REVISION.collections),
      ...(KPI_KEEPER_REVISION.actions ?? []).map((action) => action.params),
    ];
    for (const schema of schemas) {
      for (const keyword of schemaKeywords(schema)) {
        expect(SERVER_SCHEMA_KEYWORDS).toContain(keyword);
      }
    }
  });

  it("fits the server's limits", () => {
    expect(new TextEncoder().encode(KPI_KEEPER_HTML).length).toBeLessThanOrEqual(1024 * 1024);
    expect(new TextEncoder().encode(KPI_KEEPER_REVISION.guide ?? "").length).toBeLessThanOrEqual(
      16 * 1024,
    );
    expect(Object.keys(KPI_KEEPER_REVISION.collections).length).toBeLessThanOrEqual(16);
    expect(jsonBytes(KPI_KEEPER_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    expect(KPI_KEEPER_REVISION.actions?.length).toBeLessThanOrEqual(16);
    expect(KPI_KEEPER_REVISION.actions?.length ?? 0).toBeGreaterThan(0);
    for (const action of KPI_KEEPER_REVISION.actions ?? []) {
      expect(action.description.length).toBeLessThanOrEqual(2000);
    }
  });

  it("declares every action the page requests", () => {
    const requested = new Set(
      [...KPI_KEEPER_HTML.matchAll(/\bact\([^,]+, "([a-z_]+)"/g)].map((match) => match[1]),
    );
    expect([...requested].sort()).toEqual(
      KPI_KEEPER_REVISION.actions?.map((action) => action.name).sort(),
    );
  });

  it("caps untriaged and investigating changes, and counts only those statuses", () => {
    expect(KPI_KEEPER_REVISION.constraints).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          name: "one_watch",
          kind: "max_records",
          collection: "watches",
          max: 1,
        }),
        expect.objectContaining({
          name: "new_changes",
          kind: "max_records",
          collection: KPI_KEEPER_CHANGES_COLLECTION,
          max: 12,
          where: { status: "new" },
        }),
        expect.objectContaining({
          name: "active_investigations",
          kind: "max_records",
          collection: KPI_KEEPER_CHANGES_COLLECTION,
          max: 3,
          where: { status: "investigating" },
        }),
        expect.objectContaining({
          name: "retained_changes",
          kind: "max_records",
          collection: KPI_KEEPER_CHANGES_COLLECTION,
          max: 50,
        }),
        expect.objectContaining({
          name: "retained_tasks",
          kind: "max_records",
          collection: "tasks",
          max: 100,
        }),
        expect.objectContaining({
          name: "open_suggestions",
          kind: "max_records",
          collection: "suggestions",
          max: 30,
          where: { status: "open" },
        }),
        expect.objectContaining({
          kind: "reference",
          collection: "tasks",
          target: "watches",
          on_delete: "cascade",
        }),
      ]),
    );
  });

  it("binds start approval to the watch and plan revision", () => {
    const action = KPI_KEEPER_REVISION.actions?.find((item) => item.name === "start_watch");
    const params = action?.params;
    expect((params?.properties as Record<string, unknown> | undefined)?.watch_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect((params?.properties as Record<string, unknown> | undefined)?.plan_revision).toEqual({
      type: "number",
      minimum: 1,
    });
    expect(params?.required ?? []).not.toContain("request_id");
    expect(params?.required ?? []).not.toContain("watch_id");
    expect(params?.required ?? []).not.toContain("plan_revision");
    expect(action?.description).toMatch(
      /params\.watch_id\s+and params\.plan_revision are present and either does not match/,
    );
    expect(action?.description).toMatch(/plan changed[^.]*review it and press Go again/);
    expect(action?.description).toMatch(/ifVersion/);
    expect(action?.description).toMatch(/hourly stall check/);
    for (const name of ["evaluate_watch", "revise_plan"]) {
      const text =
        KPI_KEEPER_REVISION.actions?.find((item) => item.name === name)?.description ?? "";
      expect(text).toMatch(/pre-start stage \(`new`, `evaluating`, `planned` or `not_feasible`\)/);
      expect(text).toMatch(/It is already running; pause or stop it first/);
      expect(text).toMatch(/Re-check the stage after any conditional-write conflict/);
    }
    expect(KPI_KEEPER_REVISION.guide).toMatch(/pull a running watch back into planning/);
  });

  it("keeps the pass timer and stall timer in the owning space session", () => {
    const guide = KPI_KEEPER_REVISION.guide ?? "";
    const actionText = (name: string) =>
      KPI_KEEPER_REVISION.actions?.find((action) => action.name === name)?.description ?? "";
    expect(KPI_KEEPER_WATCH_SCHEMA.properties.series_timer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect(KPI_KEEPER_WATCH_SCHEMA.properties.stall_timer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect(guide).toMatch(/sys_timer_set, `seconds` = the plan's/);
    expect(guide).toMatch(/intervals under 120 seconds[^.]*report that instead of pretending/);
    expect(actionText("start_watch")).toMatch(/in this session and not the loop session/);
    const action = actionText("control_watch");
    expect(action).toMatch(/owner_session_id/);
    expect(action).toMatch(/must not start[^.]*loop/i);
    expect(action).toMatch(/not this session's child[^.]*do not change state or cancel timers/);
    expect(action).toMatch(
      /`pause`[^.]*cancel both timers[^.]*omitting `series_timer_id` and `stall_timer_id`/,
    );
    expect(action).toMatch(/`resume`[^.]*setting the pass timer and stall check again/);
    expect(action).toMatch(/`stop`[^.]*cancel both timers/);
    // A copied watch's timers belong to its source: adoption clears them without cancelling.
    expect(guide).toMatch(/owner_session_id[^.]*owner_space_id[^.]*using `if_version`/);
    expect(guide).toMatch(/never message the source loop/i);
    expect(guide).toMatch(
      /omit `series_timer_id` and `stall_timer_id` from the record without calling sys_timer_cancel/,
    );
    const measure = KPI_KEEPER_REVISION.actions?.find(
      (item) => item.name === "measure_now",
    )?.description;
    expect(measure).toMatch(/Reading the metric under the approved\s+plan is covered by Go/);
    expect(measure).toMatch(/changing shared or production systems/);
    // The schema has no null: a cleared timer ID is an omitted key, never a null value.
    expect(guide).not.toMatch(/`series_timer_id`[^.]*`null`|`stall_timer_id`[^.]*`null`/);
    // The shared stall-check mechanics themselves are pinned by the kit's guide tests.
    expect(guide).toContain("## Checking for stalls");
  });

  it("leaves answers to the sessions that ask", () => {
    expect(KPI_KEEPER_REVISION.actions?.map((item) => item.name)).not.toContain("respond_to_task");
    expect(KPI_KEEPER_REVISION.capabilities).toContain("sessions.read");
    const guide = KPI_KEEPER_REVISION.guide ?? "";
    expect(guide).toMatch(/asks them in that same session, never through the page/);
    expect(guide).toMatch(/Before Go, the space session asks pre-start questions itself/);
    expect(guide).toMatch(/stops waiting for those answers/);
    expect(guide).toMatch(/marks that change's unanswered, `todo` and `running` tasks `skipped`/);
    expect(guide).toMatch(/triage worker[^.]*so the loop keeps running its passes/);
    expect(guide).not.toMatch(/answer_id|asked_at|respond_to_task/);
  });

  it("describes a bounded change record and read-only investigations with approved fixes", () => {
    expect(KPI_KEEPER_CHANGE_SCHEMA.properties.status.enum).toEqual([
      "new",
      "investigating",
      "explained",
      "ignored",
      "dismissed",
    ]);
    expect(KPI_KEEPER_CHANGE_SCHEMA.properties.causes.maxItems).toBe(10);
    expect(KPI_KEEPER_TASK_SCHEMA.properties.kind.enum).toContain("rollback");
    expect(KPI_KEEPER_TASK_SCHEMA.properties.kind.enum).toContain("flag_change");
    const guide = KPI_KEEPER_REVISION.guide ?? "";
    const investigating = guide.slice(
      guide.indexOf("## Investigating a change"),
      guide.indexOf("## Working in parallel"),
    );
    // The loop creates the worker, because only its children are reachable with
    // sys_session_send; the worker asks the person in its own session.
    expect(investigating).toMatch(/relays the request to the loop/);
    expect(investigating).toMatch(/sys_session_create as its own child/);
    expect(investigating).toMatch(/makes the caller the parent/);
    expect(investigating).toMatch(/sys_session_send reaches only direct children/);
    expect(investigating).toMatch(/investigate read-only/);
    expect(investigating).toMatch(/A fix may be implemented and pushed to its branch/);
    expect(investigating).toMatch(/Opening its pull request needs the person's explicit approval/);
    expect(investigating).toMatch(
      /Merging, deploying, rolling back, changing a feature flag[^.]*`needs_approval`/,
    );
    expect(investigating).toMatch(/never mark a change `ignored` or `dismissed` yourself/i);
    expect(investigating).toMatch(/never leave it `investigating` without a worker/);
    expect(guide).toMatch(/never fabricate or estimate a point/);
    expect(guide).toMatch(/candidate causes found in the correlation window/);
    const investigate = KPI_KEEPER_REVISION.actions?.find(
      (action) => action.name === "investigate_change",
    );
    const text = investigate?.description ?? "";
    expect(text).toMatch(/Do not create the worker here/);
    expect(text).toMatch(/sys_session_create makes the caller the parent/);
    expect(text).toMatch(/Relay instead: send the change ID/);
    expect(text).toMatch(/to the loop session with sys_session_send/);
    expect(text).toMatch(/The loop creates the worker session with sys_session_create/);
    expect(text).toMatch(/investigates read-only/);
    expect(text).toMatch(/worker asks the person in its own session/);
    expect(text).toMatch(
      /If it cannot be\s+delivered[^.]*return the change to `new`[^.]*Resume the watch/,
    );
    expect(text).toMatch(/never leave it `investigating` without a worker/);
    expect(text).toMatch(
      /After the loop creates a task\s+linked to the change, re-read the change[^.]*retire the task/,
    );
    expect(text).toMatch(/Opening a fix pull request needs the person.s explicit approval/);
    expect(text).toMatch(/changing shared, staging or production systems need a/);
    expect(text).toMatch(/`needs_approval` task/);
  });
});

describe("kpi keeper guide rules", () => {
  const guide = KPI_KEEPER_REVISION.guide ?? "";
  it("says what the pass timer does when it fires", () => {
    expect(guide).toMatch(
      /When the pass timer fires, the space session sends the loop a request for one pass/,
    );
    expect(guide).toMatch(/the space session runs that pass itself/);
  });

  it("caps tasks in the conventions and says which settled tasks to prune", () => {
    const conventions = guide.slice(guide.indexOf("## Conventions"));
    expect(conventions).toMatch(/`tasks` is capped at 100 records/);
    expect(conventions).toMatch(/delete the oldest `done`, `failed` or `skipped` tasks/);
    expect(conventions).toMatch(/Never delete a `todo`, `running`, `needs_input`/);
  });

  it("names the errors a write gets at the store and rule-guard limits", () => {
    // The byte figures themselves are checked against the server limits by the shared contract test.
    expect(guide).toContain(`value exceeds ${SPACE_SERVICE_LIMITS.documentBytes} bytes`);
    expect(guide).toContain("This change is too large for a collection with rules");
  });
});
