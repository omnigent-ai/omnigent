import { createHash } from "node:crypto";

import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  KPI_KEEPER_CHANGES_COLLECTION,
  KPI_KEEPER_CHANGE_SCHEMA,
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
import { SPACE_INTERACTION_HELPERS, SPACE_KIT_HELPERS } from "./templateKit";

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

const WAITING_TASK = {
  watch_id: "w1",
  title: "Roll back the checkout deploy",
  kind: "rollback",
  status: "needs_approval",
  ask: "Roll back yesterday's checkout deploy?",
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
      get: (id: string) => (deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id)),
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
  const deliverActions = (items: { id: string; action: string; status: string }[]) =>
    actionListener?.({ status: "live", items } as never);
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

  it("sends the SHA-256 digest of the exact question content and saves the first answer", async () => {
    const { load, writes, requests, ready } = startKeeper();
    const task = {
      ...WAITING_TASK,
      ask: "Roll back **café**?",
      options: ["yes", "no"],
      asked_at: "2026-12-01T10:00:00Z",
    };
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING }, tasks: { t1: task } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    typeInto("#resp-t1", "Roll it back");
    button("Approve")?.click();
    expect(requests).toHaveLength(1);
    const params = requests[0].params as {
      answer_id: string;
      question: string;
      asked_at: string;
    };
    const fingerprint = JSON.stringify([
      task.status,
      task.title,
      task.kind,
      task.ask,
      "",
      task.options,
      task.asked_at,
    ]);
    expect(params.question).toBe(createHash("sha256").update(fingerprint).digest("hex"));
    expect(params.asked_at).toBe(task.asked_at);
    expect(requests[0].writesBefore).toBe(0);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "tasks",
      id: "t1",
      value: {
        response: { decision: "approve", answer_id: params.answer_id, text: "Roll it back" },
      },
    });
  });

  it("keeps the first response when a conflicting answer wins", async () => {
    let injected = false;
    const firstResponse = { decision: "reject", text: "No", answer_id: "first-answer" };
    const { load, requests, writes, conflicts, ready } = startKeeper({
      replaceHook: async (name, id, value, replace, options) => {
        if (!injected && name === "tasks" && (value as { response?: unknown }).response) {
          injected = true;
          await replace(id, {
            ...WAITING_TASK,
            asked_at: "2026-12-01T10:00:00Z",
            response: firstResponse,
          });
        }
        return replace(id, value, options);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      tasks: { t1: { ...WAITING_TASK, asked_at: "2026-12-01T10:00:00Z" } },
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

  it("requests an investigation from a new change, without writing first", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING }, changes: { r1: NEW_CHANGE } });
    await waitFor(() => expect(button("Investigate")).toBeDefined());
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
    const { load, writes, requests, failing, ready, collection, listeners, deliverActions } =
      startKeeper({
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
    // The first triage write fails; Retry appears while nothing has been written.
    failing.changes = 1;
    button("Ignore")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(writes).toHaveLength(0);
    // A linked, unanswered task arrives: Retry must re-check the triage guards too.
    const linked = await collection("tasks").create(
      {
        watch_id: "w1",
        change_id: "r1",
        title: "How should this change be triaged?",
        kind: "investigate",
        status: "needs_input",
        ask: "Investigate this change, a known cause, or ignore it?",
      },
      { id: "t1" },
    );
    listeners.tasks?.({ status: "live", items: [linked], nextCursor: null } as never);
    writes.splice(0); // the test's own task write is not the page's doing
    await waitFor(() => expectDisabled("r1", "Ignore", true));
    expectDisabled("r1", "Dismiss", true);
    button("Retry")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Answer or reject its open task first."),
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(writes).toHaveLength(0);
    // Resolving the task (not unlinking it) unblocks the retry, which then succeeds.
    const skipped = await collection("tasks").replace("t1", {
      ...(linked.value as Record<string, unknown>),
      status: "skipped",
    });
    listeners.tasks?.({ status: "live", items: [skipped], nextCursor: null } as never);
    writes.splice(0);
    await waitFor(() => expectDisabled("r1", "Ignore", false));
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "changes",
      id: "r1",
      value: { status: "ignored" },
    });
    expect(requests).toHaveLength(2); // only the two investigations were requested
    // One triage write at a time: a pending dismissal keeps the sibling control off.
    const dismiss = [...document.querySelectorAll("button")].find(
      (candidate) => candidate.textContent?.trim() === "Dismiss",
    ) as HTMLButtonElement;
    dismiss.click();
    // While the dismissal write is in flight the change's other control is locked.
    await waitFor(() => expect(changeButton("r2", "Saving…")).toBeDefined());
    expect(changeButton("r2", "Investigate")?.disabled).toBe(true);
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(writes).toHaveLength(1);
    releaseDismiss();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toMatchObject({
      collection: "changes",
      id: "r2",
      value: { status: "dismissed" },
    });
  });

  it("keeps triage off while answers to the changes' triage tasks are in flight", async () => {
    const { load, writes, requests, ready, deliverActions } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      watches: { w1: WATCHING },
      changes: { r1: NEW_CHANGE, r2: { ...NEW_CHANGE, title: "Error rate dipped below the band" } },
      tasks: {
        t1: {
          watch_id: "w1",
          change_id: "r1",
          title: "How should the spike be triaged?",
          kind: "investigate",
          status: "needs_input",
          ask: "Investigate the spike, a known cause, or ignore it?",
          options: ["Investigate", "Ignore it"],
        },
        t2: {
          watch_id: "w1",
          change_id: "r2",
          title: "How should the dip be triaged?",
          kind: "investigate",
          status: "needs_input",
          ask: "Investigate the dip, a known cause, or ignore it?",
          options: ["Investigate", "Ignore it"],
        },
      },
    });
    const changeButton = (changeId: string, label: string) =>
      [...document.querySelectorAll(`[data-omnigent-ref="changes/${changeId}"] button`)].find(
        (candidate) => candidate.textContent?.trim() === label,
      ) as HTMLButtonElement | undefined;
    await waitFor(() => expect(button("Investigate")).toBeDefined());
    // The needs-panel option comes before the change card's own Investigate button.
    button("Investigate")?.click();
    await waitFor(() => expect(requests).toHaveLength(1));
    // The receipt arrived; the answer action is still open, so the first change's
    // triage and its Investigate stay off.
    await waitFor(() => expect(writes).toHaveLength(1));
    // The answered task leaves Waiting on you once a render runs.
    await waitFor(() => expect(document.body.textContent).not.toContain("Investigate the spike"));
    await waitFor(() => expect(changeButton("r1", "Ignore")?.disabled).toBe(true));
    expect(changeButton("r1", "Investigate")?.disabled).toBe(true);
    // The second change is answered too; each stays guarded by its own action.
    button("Investigate")?.click();
    await waitFor(() => expect(requests).toHaveLength(2));
    await waitFor(() => expect(changeButton("r2", "Ignore")?.disabled).toBe(true));
    await waitFor(() => expect(changeButton("r2", "Investigate")?.disabled).toBe(true));
    ignoreClicks();
    // Completing the first answer unlocks only the first change.
    deliverActions([{ id: "a1", action: "respond_to_task", status: "done" }]);
    await waitFor(() => expect(changeButton("r1", "Ignore")?.disabled).toBe(false));
    expect(changeButton("r2", "Ignore")?.disabled).toBe(true);
    deliverActions([{ id: "a2", action: "respond_to_task", status: "done" }]);
    await waitFor(() => expect(changeButton("r2", "Ignore")?.disabled).toBe(false));
    function ignoreClicks() {
      for (const changeId of ["r1", "r2"]) {
        changeButton(changeId, "Ignore")?.click();
        changeButton(changeId, "Dismiss")?.click();
      }
    }
    expect(writes.slice(2)).toHaveLength(0);
  });

  it("refuses triage while the change still has a linked waiting task", async () => {
    const { load, writes, requests, ready, collection, listeners, pages } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ watches: { w1: WATCHING }, changes: { r1: NEW_CHANGE } });
    const linkedTask = {
      watch_id: "w1",
      change_id: "r1",
      title: "Roll back the checkout deploy",
      kind: "rollback",
      status: "needs_approval",
      ask: "Roll back yesterday's deploy?",
    };
    // A question is created in storage without a snapshot, so the page's cached task
    // view does not know it when triage is confirmed.
    const created = await collection("tasks").create(linkedTask, { id: "t1" });
    pages.tasks = { "": { items: [created], nextCursor: null } };
    writes.splice(0); // the test's own task write is not the page's doing
    await waitFor(() => expect(button("Dismiss")).toBeDefined());
    button("Dismiss")?.click();
    // The mutation's storage re-read finds the question and refuses the dismissal.
    await waitFor(() =>
      expect(document.body.textContent).toContain("Answer or reject its open task first."),
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(writes).toHaveLength(0);
    // Once the question reaches the page it stays visible and answerable, never
    // hidden by a triaged parent.
    listeners.tasks?.({ status: "live", items: [created], nextCursor: null } as never);
    await waitFor(() =>
      expect(document.querySelector('section[aria-label="Waiting on you"]')).not.toBeNull(),
    );
    expect(button("Approve")?.disabled).toBe(false);
    // The pending approval is retired first; then the dismissal goes through and
    // retires the question: it leaves Waiting on you and cannot be answered.
    const skipped = await collection("tasks").replace("t1", { ...linkedTask, status: "skipped" });
    expect(skipped.value).toMatchObject({ change_id: "r1", status: "skipped" });
    pages.tasks = { "": { items: [skipped], nextCursor: null } };
    listeners.tasks?.({ status: "live", items: [skipped], nextCursor: null } as never);
    await waitFor(() => expect(button("Dismiss")?.disabled).toBe(false));
    writes.splice(0); // the test's own skip write is not the page's doing
    button("Dismiss")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "changes",
      id: "r1",
      value: { status: "dismissed" },
    });
    await waitFor(() =>
      expect(document.querySelector('section[aria-label="Waiting on you"]')).toBeNull(),
    );
    expect(button("Approve")).toBeUndefined();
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
        // The first click only opened the confirmation.
        await waitFor(() =>
          expect(document.body.textContent).toContain("Stop the watch and wrap up?"),
        );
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
    expect(button("Approve")?.disabled).toBe(true);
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
      const legend = document.querySelector(".legend");
      expect(legend?.textContent).toContain("Target (objective)");
      expect(legend?.textContent).toContain("Threshold (band edge)");
      expect(legend?.textContent).not.toContain("Objective");
    }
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
      /`pause`[^.]*cancel both timers[^.]*clearing `series_timer_id` and `stall_timer_id`/,
    );
    expect(action).toMatch(/`resume`[^.]*setting the pass timer and stall check again/);
    expect(action).toMatch(/`stop`[^.]*cancel both timers/);
    const measure = KPI_KEEPER_REVISION.actions?.find(
      (item) => item.name === "measure_now",
    )?.description;
    expect(measure).toMatch(/Reading the metric under the approved\s+plan is covered by Go/);
    expect(measure).toMatch(/changing shared or production systems/);
    // The shared stall-check mechanics themselves are pinned by the kit's guide tests.
    expect(guide).toContain("## Checking for stalls");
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
    // sys_session_send; answers follow the owner-to-loop-to-worker route.
    expect(investigating).toMatch(/relays the request to the loop/);
    expect(investigating).toMatch(/sys_session_create as its own child/);
    expect(investigating).toMatch(/makes the caller the parent/);
    expect(investigating).toMatch(/sys_session_send reaches only direct children/);
    expect(investigating).toMatch(/investigate read-only/);
    expect(investigating).toMatch(/A fix may be implemented and its pull request opened/);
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
    expect(text).toMatch(/owner-to-loop-to-worker route of respond_to_task/);
    expect(text).toMatch(
      /If it cannot be\s+delivered[^.]*return the change to `new`[^.]*Resume the watch/,
    );
    expect(text).toMatch(/never leave it `investigating` without a worker/);
    expect(text).toMatch(
      /After the loop creates a task\s+linked to the change, re-read the change[^.]*retire the task/,
    );
    expect(text).toMatch(/fix pull request is allowed/);
    expect(text).toMatch(/changing shared, staging or production systems need a/);
    expect(text).toMatch(/`needs_approval` task/);
  });

  it("routes task answers through the loop with question identity", () => {
    const action =
      KPI_KEEPER_REVISION.actions?.find((item) => item.name === "respond_to_task")?.description ??
      "";
    expect(action).toMatch(/stage is `new`, `evaluating`, `planned` or `not_feasible`/);
    expect(action).toMatch(/no owner or loop is required/i);
    expect(action).toMatch(/task ID and answer to the loop session/);
    expect(action).toMatch(/loop relays it to the worker/);
    expect(action).toMatch(/task's change is\s+`ignored` or `dismissed`[^.]*do no work/);
    expect(action).toMatch(/already triaged/);
    expect(action).toMatch(/Do not send directly to the task's session/);
    expect(action).toMatch(/ifVersion/);
    expect(KPI_KEEPER_TASK_SCHEMA.properties.response.properties.answer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect(KPI_KEEPER_TASK_SCHEMA.properties.asked_at).toEqual({ type: "string", maxLength: 40 });
    const guide = KPI_KEEPER_REVISION.guide ?? "";
    expect(guide).toMatch(/owner_session_id[^.]*owner_space_id[^.]*using `if_version`/i);
    expect(guide).toMatch(/never message the source loop/i);
    expect(guide).toMatch(/not server-enforced/i);
    expect(guide).toMatch(/stops the related `todo` or `running` work/);
    expect(guide).toMatch(/answering it does no work/);
    expect(guide).toMatch(/re-reading the linked tasks from storage right before writing/);
    expect(guide).toMatch(
      /a question that races with a dismissal is retired with a reason, never left waiting invisibly/,
    );
    expect(guide).toMatch(
      /re-read the change: if it is now triaged, retire the new task[^.]*closes the window/,
    );
  });
});
