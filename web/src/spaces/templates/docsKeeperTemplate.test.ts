import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  DOCS_KEEPER_HTML,
  DOCS_KEEPER_POLLING,
  DOCS_KEEPER_DRIFT_SCHEMA,
  DOCS_KEEPER_ITEM_SCHEMA,
  DOCS_KEEPER_KEEPER_SCHEMA,
  DOCS_KEEPER_REVISION,
} from "./docsKeeperTemplate";
import {
  SERVER_SCHEMA_KEYWORDS,
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  type TemplateListener,
  type TemplateDoc,
} from "./templateTestKit";

const COLLECTIONS = ["keepers", "suggestions", "items", "drifts", "tasks"] as const;
type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;
interface WriteOptions {
  ifVersion?: string;
  idempotencyKey?: string;
}

const SUGGESTION = {
  title: "Docs and runbooks of the sample jobs service",
  status: "open",
  description: "Recent changes touched behavior that docs/export.md and a runbook still describe.",
  target: { repo: "jobs-service", docs_paths: ["docs/", "runbooks/README.md"] },
  evidence: [
    {
      session_id: "s1",
      title: "Remove the legacy export command",
      note: "Two pages still named the flag",
    },
  ],
};

const ACTIVE = {
  title: "Docs and runbooks of the sample jobs service",
  stage: "active",
  source: "suggested",
  target: { repo: "jobs-service", docs_paths: ["docs/", "runbooks/README.md"] },
  plan: {
    revision: 1,
    summary: "A pass a day; one doc PR per merged change.",
    cadence_interval_s: 86400,
    doc_pr_mode: "per_pr",
    open_pr_cap: 5,
    drift_cadence_days: 7,
    stale_definition:
      "A page is stale when it names a file, flag or step the change removed or changed.",
  },
  checkpoint: { last_pr: "#482", since: "2026-11-30T10:00:00Z" },
  status_note: "Pass finished 2h ago.",
};

const PLANNED = {
  ...ACTIVE,
  stage: "planned",
  status_note: undefined,
  checkpoint: undefined,
};

const ITEM_REVIEW = {
  keeper_id: "k1",
  title: "Remove the legacy export command",
  source_pr: "#482",
  merged_at: "2026-11-30T09:00:00Z",
  change_summary: "Two pages and a runbook still described the removed flag.",
  affected_pages: ["docs/export.md", "runbooks/export-failure.md"],
  status: "in_review",
  open: true,
  pr_open: true,
  doc_pr: "#61",
};

const MERGE_TASK = {
  keeper_id: "k1",
  item_id: "i1",
  title: "Merge doc PR #61 (export docs for #482)",
  kind: "merge",
  status: "needs_approval",
  ask: "Merge doc PR **#61**? Review is approved and checks are green.",
};

const DRIFT_TASK = {
  keeper_id: "k1",
  drift_id: "d1",
  title: "Decide what to do with the removed --watch flag",
  kind: "drift_fix",
  status: "needs_input",
  ask: "The quickstart still shows `--watch`, which the command no longer takes. How should the page handle it?",
  options: [
    "Document that watching is now the default",
    "Remove the flag from the example",
    "Dismiss",
  ],
};

const ITEM_DRAFTING = {
  keeper_id: "k1",
  title: "Rename the jobs list API field",
  source_pr: "#479",
  merged_at: "2026-11-30T08:00:00Z",
  change_summary: "The API reference uses the old field name.",
  affected_pages: ["docs/api.md"],
  status: "drafting",
  open: true,
  pr_open: false,
};

const DRIFT = {
  keeper_id: "k1",
  page: "docs/quickstart.md",
  finding: "Names the removed `--watch` flag.",
  status: "flagged",
  open: true,
  pr_open: false,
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
  request,
  createHook,
}: {
  preview?: boolean;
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
  const { listeners, writes, pages, collection: rawCollection } = recordingCollections();
  const deleted = new Set<string>();
  const known: Record<string, string[]> = {};
  let revision = 1;
  const collection = (name: string) => {
    const inner = rawCollection(name);
    // The page's dismissal re-reads linked tasks with list(); serve the stored records when a
    // test has not scripted continuation pages for the collection.
    const getDoc = (id: string) =>
      deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id);
    const list = async (page: { cursor?: string }) => {
      const scripted = pages[name]?.[page?.cursor ?? ""];
      if (scripted !== undefined || pages[name] !== undefined) return inner.list(page);
      const ids = known[name] ?? [];
      const items = (await Promise.all(ids.map((id) => getDoc(id)))).filter(Boolean);
      return { items, nextCursor: null };
    };
    const checkVersion = async (id: string, options?: WriteOptions) => {
      const current = deleted.has(name + "/" + id) ? null : await inner.get(id);
      if (options?.ifVersion && current?.version !== options.ifVersion) {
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
      list,
      create: (value: unknown, options: { id?: string; idempotencyKey?: string } = {}) => {
        const result = createHook
          ? createHook(name, value, options, inner.create)
          : inner.create(value, options);
        (known[name] ??= []).push(options.id ?? "x");
        return result;
      },
      replace: checkedReplace,
      get: getDoc,
      delete: async (id: string, options?: WriteOptions) => {
        await checkVersion(id, options);
        await inner.delete();
        deleted.add(name + "/" + id);
        return { deleted: true };
      },
    };
  };
  /** Each request, with how many records the page had written before it. */
  const requests: { action: string; params: unknown; writesBefore: number }[] = [];
  let actionListener: TemplateListener | null = null;
  const client = {
    context: {
      app: { id: "app1", name: "Docs keeper" },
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
        return Promise.resolve({ actionId: `a${requests.length}`, delivery: "sent" });
      },
      watch: (listener: TemplateListener) => {
        actionListener = listener;
        return { dispose: () => undefined, refresh: () => undefined };
      },
    },
  };
  bootTemplatePage(DOCS_KEEPER_HTML, client);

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
  /** Reports every requested action done, so a follow-up click is not held by an open one. */
  const finishActions = () =>
    actionListener?.({
      status: "live",
      items: requests.map((entry, index) => ({
        id: `a${index + 1}`,
        action: entry.action,
        params: entry.params,
        status: "done",
      })),
    } as never);
  return {
    load,
    writes,
    requests,
    listeners,
    collection,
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

describe("docs keeper template", () => {
  it("asks which docs should stay current, writes nothing, and scans sessions when asked", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() =>
      expect(document.body.textContent).toContain("Which docs should stay current?"),
    );
    expect(document.body.textContent).toContain(
      "People with access to this space can see the suggestions and the session details they cite.",
    );
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(writes).toHaveLength(0);
    button("Scan recent sessions")?.click();
    expect(requests).toEqual([{ action: "scan_sessions", params: {}, writesBefore: 0 }]);
  });

  it("keeps a picked suggestion: creates the one keeper, then requests its check", async () => {
    const attempts: { value: unknown; key: string | undefined }[] = [];
    let saved: TemplateDoc | undefined;
    const { load, writes, requests, ready } = startKeeper({
      createHook: async (name, value, options, create) => {
        if (name !== "keepers") return create(value, options);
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

    await waitFor(() => expect(button("Keep these current")).toBeDefined());
    button("Keep these current")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(attempts).toHaveLength(2);
    expect(attempts[0].key).toBeTruthy();
    expect(attempts[1]).toEqual(attempts[0]);
    expect(writes[0]).toMatchObject({
      collection: "keepers",
      op: "create",
      value: {
        title: SUGGESTION.title,
        stage: "new",
        source: "suggested",
        target: SUGGESTION.target,
      },
    });
    // Requested right after the create, before the suggestion is marked picked.
    expect(requests).toEqual([
      {
        action: "evaluate_target",
        params: { keeper_id: writes[0].id, request_id: expect.any(String) },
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

  it("writes nothing for an empty target and keeps a named one", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Keep these docs current")).toBeDefined());
    button("Keep these docs current")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Name the docs set first."));
    expect(writes).toHaveLength(0);
    expect(requests).toHaveLength(0);
    typeInto("#own-title", "Docs of the sample billing service");
    button("Keep these docs current")?.click();
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toMatchObject({
      collection: "keepers",
      op: "create",
      value: { title: "Docs of the sample billing service", stage: "new", source: "user" },
    });
    expect(requests).toEqual([
      {
        action: "evaluate_target",
        params: { keeper_id: writes[0].id, request_id: expect.any(String) },
        writesBefore: 1,
      },
    ]);
  });

  it("offers a set-aside suggestion again after a fresh no-keeper check", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: { ...SUGGESTION, status: "picked" } } });
    await waitFor(() => expect(button("Offer again")).toBeDefined());
    button("Offer again")?.click();
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "saved" },
    });
    expect(requests).toHaveLength(0);
  });

  it("shows the running queue and requests a pass and a drift sweep when asked", async () => {
    const { load, requests, listeners, collection, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: ACTIVE },
      items: { i1: ITEM_REVIEW },
      drifts: { d1: DRIFT },
      tasks: { t1: MERGE_TASK },
    });

    await waitFor(() => expect(document.body.textContent).toContain("Queue"));
    expect(byId("crumb").textContent).toContain("sample jobs service");
    expect(document.body.textContent).toContain("Doc PR: #61");
    expect(document.body.textContent).toContain("docs/export.md");
    expect(document.body.textContent).toContain("#482");
    expect(document.body.textContent).toContain("Waiting on you (1)");
    expect(document.body.textContent).toContain("Checkpoint");
    expect(document.body.textContent).toContain("#482");
    expect(document.body.textContent).toContain("Of the plan's cap (5)");
    // An open drift PR counts beside the item's: one item PR plus one drift PR.
    await listeners.drifts?.({
      status: "live",
      items: [
        await (async () => {
          await collection("drifts").create(
            { ...DRIFT, status: "fixing", pr_open: true, doc_pr: "#62" },
            { id: "d2" },
          );
          return collection("drifts").get("d2");
        })(),
      ],
      nextCursor: null,
    } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Open doc PRs2"));
    button("Run a pass now")?.click();
    await waitFor(() => expect(requests.some((entry) => entry.action === "run_pass")).toBe(true));
    const pass = requests.find((entry) => entry.action === "run_pass") as {
      action: string;
      params: Record<string, unknown>;
    };
    expect(pass.params).toEqual({});
    button("Check for drift")?.click();
    await waitFor(() =>
      expect(requests.some((entry) => entry.action === "run_drift_sweep")).toBe(true),
    );
  });

  it("records an approve answer on a merge task waiting on the person", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: ACTIVE }, tasks: { t1: MERGE_TASK } });

    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    expect(document.querySelectorAll("form")).toHaveLength(0);
    expect(document.body.textContent).toContain("Merge doc PR #61");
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

  it("offers a drift question's options and sends the chosen answer", async () => {
    const { load, requests, writes, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: ACTIVE }, drifts: { d1: DRIFT }, tasks: { t2: DRIFT_TASK } });
    await waitFor(() => expect(byId("needs-t2")).not.toBeNull());
    expect(byId("needs-t2").textContent).toContain("Needs input");
    button("Remove the flag from the example")?.click();
    expect(requests).toEqual([
      {
        action: "respond_to_task",
        params: {
          task_id: "t2",
          decision: "answer",
          text: "Remove the flag from the example",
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
      id: "t2",
      value: { response: { decision: "answer", text: "Remove the flag from the example" } },
    });
  });

  it("dismisses an open item after confirmation, and offers no Dismiss while its doc PR is open", async () => {
    const { load, writes, collection, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: ACTIVE },
      items: {
        i1: ITEM_REVIEW,
        i2: ITEM_DRAFTING,
        i3: { ...ITEM_REVIEW, source_pr: "#471", status: "merged", open: false, pr_open: false },
      },
    });
    await waitFor(() => expect(byId("crumb").textContent).not.toBe(""));
    const card = [...document.querySelectorAll(".card")].find(
      (candidate) => candidate.querySelector("h3")?.textContent === "Queue",
    ) as HTMLElement;
    // Only the drafting item (no open doc PR) offers Dismiss; the finished one offers none.
    expect(
      [...card.querySelectorAll("button")].filter((b) => b.textContent === "Dismiss"),
    ).toHaveLength(1);
    button("Dismiss")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Dismiss this item?"));
    expect(writes).toHaveLength(0);
    // The loop opens the doc PR after the confirmation is on screen; confirming must refuse.
    await collection("items").replace("i2", { ...ITEM_DRAFTING, pr_open: true });
    const refused = writes.length;
    button("Dismiss")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Its doc pull request is now open"),
    );
    expect(writes.length).toBe(refused);
  });

  it("dismisses an item with linked questions, withdrawing them from Waiting on you", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: ACTIVE },
      items: { i2: ITEM_DRAFTING },
      tasks: {
        t9: {
          keeper_id: "k1",
          item_id: "i2",
          title: "Decide the pagination default",
          kind: "docs_update",
          status: "needs_input",
          ask: "Which default should the docs show?",
          options: ["Keep 20", "Use 100"],
        },
        t11: {
          keeper_id: "k1",
          item_id: "i2",
          title: "Merge doc PR #58",
          kind: "merge",
          status: "needs_approval",
          ask: "Merge doc PR **#58**?",
        },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (2)"));
    button("Dismiss")?.click();
    // The confirmation says what the dismissal withdraws; the count is informational.
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Dismiss this item? This also withdraws its 2 open questions.",
      ),
    );
    button("Dismiss")?.click(); // confirm
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toMatchObject({
      collection: "items",
      id: "i2",
      value: { status: "dismissed", open: false, pr_open: false },
    });
    // The withdrawn question and approval leave Waiting on you, and nothing can answer them.
    await waitFor(() => expect(document.body.textContent).not.toContain("Waiting on you"));
    expect(requests).toHaveLength(0);
    // The tasks card keeps the records with their withdrawn state, without answer controls.
    const tasksCard = [...document.querySelectorAll(".card")].find(
      (candidate) => candidate.querySelector("h3")?.textContent === "Tasks",
    ) as HTMLElement;
    expect(tasksCard.textContent).toContain("Decide the pagination default");
    expect(tasksCard.querySelector("button.badge-button")).toBeNull();
  });

  it("dismisses a drift with an open question, withdrawing it, and hides a dismissed parent's question", async () => {
    const { load, writes, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: ACTIVE },
      drifts: { d1: DRIFT },
      tasks: {
        t2: DRIFT_TASK,
        // The loop dismissed this item; its linked question must not dispatch work.
        t3: {
          keeper_id: "k1",
          item_id: "i9",
          title: "Pick the export defaults",
          kind: "docs_update",
          status: "needs_input",
          ask: "Which defaults?",
        },
      },
      items: { i9: { ...ITEM_DRAFTING, source_pr: "#470", status: "dismissed", open: false } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    // The dismissed parent's question is hidden from Waiting on you (it stays in the task list).
    const panel = () =>
      document.querySelector('section[aria-label="Waiting on you"]') as HTMLElement;
    expect(panel().textContent).not.toContain("Pick the export defaults");
    expect(panel().textContent).toContain("Decide what to do with the removed --watch flag");
    // The flagged drift's Dismiss lives in the Drift card (the question's own Dismiss option
    // in Waiting on you comes first in the DOM and must not be hit). Re-query the card each
    // time: a click re-renders and replaces the old nodes.
    const driftDismiss = () => {
      const card = [...document.querySelectorAll(".card")].find(
        (candidate) => candidate.querySelector("h3")?.textContent === "Drift",
      ) as HTMLElement;
      return [...card.querySelectorAll("button")].find(
        (candidate) => candidate.textContent === "Dismiss",
      ) as HTMLButtonElement;
    };
    expect(driftDismiss()).toBeDefined();
    driftDismiss().click();
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Dismiss this finding? This also withdraws its 1 open question.",
      ),
    );
    driftDismiss().click(); // confirm
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toMatchObject({
      collection: "drifts",
      id: "d1",
      value: { status: "dismissed", open: false, pr_open: false },
    });
    // The withdrawn question leaves Waiting on you, and no answer can be dispatched for it.
    await waitFor(() => expect(document.body.textContent).not.toContain("Waiting on you"));
    expect(requests).toHaveLength(0);
  });

  it("refuses to dismiss a drift whose fix PR opened, even with no question", async () => {
    const { load, writes, collection, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: ACTIVE },
      drifts: {
        d1: DRIFT,
        d2: {
          ...DRIFT,
          page: "runbooks/oncall.md",
          finding: "Stale steps.",
          status: "fixing",
          pr_open: true,
          doc_pr: "#62",
        },
      },
    });
    await waitFor(() => expect(byId("crumb").textContent).not.toBe(""));
    const driftCard = [...document.querySelectorAll(".card")].find(
      (candidate) => candidate.querySelector("h3")?.textContent === "Drift",
    ) as HTMLElement;
    // Only the finding without a PR offers Dismiss.
    expect(
      [...driftCard.querySelectorAll("button")].filter((b) => b.textContent === "Dismiss"),
    ).toHaveLength(1);
    button("Dismiss")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Dismiss this finding?"));
    // The stored drift opens its PR after the confirmation is on screen; confirming must refuse.
    await collection("drifts").replace("d1", {
      ...DRIFT,
      status: "fixing",
      pr_open: true,
      doc_pr: "#63",
    });
    const refused = writes.length; // the harness's own replace counts; the dismissal must add none
    // No question exists here, so the only Dismiss buttons are the drift card's (fresh query).
    button("Dismiss")?.click(); // confirm
    await waitFor(() =>
      expect(document.body.textContent).toContain("Its doc pull request is now open"),
    );
    expect(writes.length).toBe(refused);
  });

  it("disables dismissing an item while its answer request is unsent or unresolved", async () => {
    let failRequest: ((error: unknown) => void) | undefined;
    const { load, requests, ready } = startKeeper({
      request: (action) =>
        action === "respond_to_task"
          ? new Promise((_resolve, reject) => {
              failRequest = reject;
            })
          : Promise.resolve({ actionId: "a1", delivery: "sent" }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: ACTIVE },
      items: { i1: ITEM_DRAFTING },
      tasks: { t1: { ...MERGE_TASK, item_id: "i1" } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    // While the answer request is still in flight, its question-scoped lock holds Dismiss off.
    button("Approve")?.click();
    expect(requests[0].action).toBe("respond_to_task");
    await waitFor(() => expect((button("Dismiss") as HTMLButtonElement).disabled).toBe(true));
    // The request then fails with an unknown outcome; the unresolved lock keeps it off.
    failRequest!(
      Object.assign(new Error("receipt lost"), {
        code: "DEADLINE_EXCEEDED",
        operationId: "resp-op",
      }),
    );
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect((button("Dismiss") as HTMLButtonElement).disabled).toBe(true);
  });

  it("binds go to the viewed plan and refuses a stale request after the plan changes", async () => {
    const { load, requests, listeners, collection, ready } = startKeeper({
      request: () => Promise.reject(gateRefusal()),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: PLANNED } });
    await waitFor(() => expect(button("Go: keep these docs current")).toBeDefined());
    button("Go: keep these docs current")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect((requests[0].params as { plan_revision?: number }).plan_revision).toBe(1);
    // The plan moved to revision 2 in the meantime; the stale retry is withdrawn, not resent.
    const changed = JSON.parse(JSON.stringify(PLANNED)) as typeof PLANNED;
    changed.plan.revision = 2;
    const doc = await collection("keepers").replace("k1", changed);
    listeners.keepers?.({ status: "live", items: [doc], nextCursor: null } as never);
    await waitFor(() => expect(button("Retry")).toBeUndefined());
    expect(document.body.textContent).toContain("revision 2");
    expect(requests).toHaveLength(1);
  });

  it("sends successful plan feedback and go bound to the keeper and revision", async () => {
    const { load, writes, requests, finishActions, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: PLANNED } });
    await waitFor(() => expect(button("Revise plan with feedback")).toBeDefined());
    typeInto("#fb-plan", "Run runbooks first");
    button("Revise plan with feedback")?.click();
    // The request carries the viewed keeper and revision, and precedes any record write.
    expect(requests[0]).toMatchObject({
      action: "revise_plan",
      params: {
        feedback: "Run runbooks first",
        keeper_id: "k1",
        plan_revision: 1,
        request_id: expect.any(String),
      },
      writesBefore: 0,
    });
    await waitFor(() => expect(writes.length).toBe(1));
    expect(writes[0]).toMatchObject({ collection: "keepers", id: "k1", op: "replace" });
    const revised = writes[0].value as { feedback: { text: string; kind: string }[] };
    expect(revised.feedback.at(-1)).toMatchObject({ text: "Run runbooks first", kind: "feedback" });
    finishActions(); // the revise action completes; Go is no longer held by an open action
    await waitFor(() => expect(button("Go: keep these docs current")?.disabled).toBe(false));
    button("Go: keep these docs current")?.click();
    await waitFor(() => expect(requests.length).toBe(2));
    expect(requests[1]).toMatchObject({
      action: "start_keeper",
      // The feedback draft was cleared by the revise save, so Go carries no note.
      params: { keeper_id: "k1", plan_revision: 1, request_id: expect.any(String) },
      writesBefore: 1,
    });
    await waitFor(() => expect(writes.length).toBe(2));
    const gone = writes[1].value as { feedback: { text: string; kind: string }[] };
    expect(gone.feedback.at(-1)).toMatchObject({ text: "Go", kind: "go" });
  });

  it.each([
    ["Pause", "active", "pause"],
    ["Resume", "paused", "resume"],
    ["Stop", "active", "stop"],
    ["Keep going", "done", "resume"],
  ])("wires the %s control to control_keeper", async (label, stage, command) => {
    const { load, requests, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: { ...ACTIVE, stage } } });
    await waitFor(() => expect(button(label as string)).toBeDefined());
    if (label === "Stop") {
      button("Stop")?.click();
      await waitFor(() =>
        expect(document.body.textContent).toContain("Stop keeping these docs current"),
      );
      button("Stop")?.click(); // confirm
    } else {
      button(label as string)?.click();
    }
    await waitFor(() => expect(requests.length).toBe(1));
    expect(requests[0]).toMatchObject({ action: "control_keeper", params: { command } });
  });

  // The planned card's cadence and doc PR wording, over one input matrix. Schema bounds are
  // asserted at the revision layer (see the caps test).
  it.each([
    [
      "renders a planned keeper's Docs set card without [object placeholders",
      86400,
      (text: string) => {
        expect(text).toContain("One per source PR, at most 5 open");
        expect(text).not.toContain("[object");
        expect(text).toContain("A pass every day");
        expect(text).toContain("Every day");
        expect(text).not.toContain("1 day");
      },
    ],
    [
      "names sub-day cadences in natural units",
      43200,
      (text: string) => {
        expect(text).toContain("Every 12 hours");
        expect(text).toContain("A pass every 12 hours");
      },
    ],
    [
      "renders the timer limit's boundary cadences",
      1000000,
      (text: string) => {
        expect(text).toContain("A pass every 1000000 seconds");
      },
    ],
    [
      "renders no schedule above the timer limit",
      1000001,
      (text: string) => {
        expect(text).toContain("Docs set");
        expect(text).not.toContain("A pass every");
      },
    ],
  ])("%s", async (_name, cadence, assertions) => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: { ...PLANNED, plan: { ...PLANNED.plan, cadence_interval_s: cadence } } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Docs set"));
    assertions(document.body.textContent ?? "");
  });

  it("discards a planned target and restores its suggestion", async () => {
    const { load, writes, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: { k1: PLANNED },
      suggestions: { g1: { ...SUGGESTION, status: "picked" } },
    });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Discard this target and its plan?"),
    );
    button("Discard")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Which docs should stay current?"),
    );
    await waitFor(() => expect(writes.some((w) => w.collection === "suggestions")).toBe(true));
    expect(writes.find((w) => w.collection === "suggestions")).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "saved" },
    });
  });

  it("refuses to discard a keeper that has already started", async () => {
    const { load, writes, collection, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: PLANNED } });
    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Discard this target and its plan?"),
    );
    // The keeper starts in storage while the stale confirmation is on screen.
    const before = writes.length;
    await collection("keepers").replace("k1", { ...PLANNED, stage: "active" }); // harness write
    button("Discard")?.click(); // confirm
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "This keeper has already started or is being evaluated",
      ),
    );
    expect(document.body.textContent).toContain("sample jobs service");
    expect(writes.length).toBe(before + 1); // the refusal itself wrote nothing
  });

  it("shows an example queue in a template preview, with its controls off", async () => {
    const { load, writes, ready } = startKeeper({ preview: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("Example queue."));
    expect(document.body.textContent).toContain("Waiting on you (3)");
    expect(byId("needs-t2").textContent).toContain("Needs input");
    const optionButtons = [...byId("needs-t2").querySelectorAll("button")].filter(
      (b) =>
        (b.textContent || "").startsWith("Document") || (b.textContent || "").startsWith("Remove"),
    );
    expect(optionButtons.length).toBeGreaterThanOrEqual(2);
    expect(optionButtons.every((candidate) => candidate.disabled)).toBe(true);
    expect(button("Approve")?.disabled).toBe(true);
    expect(button("Run a pass now")?.disabled).toBe(true);
    expect(button("Pause")?.disabled).toBe(true);
    expect(document.body.textContent).toContain("Doc PR: #61");
    expect(writes).toHaveLength(0);
  });
});

describe("docs keeper revision", () => {
  it("uses only schema keywords the server accepts", () => {
    const schemas = [
      ...Object.values(DOCS_KEEPER_REVISION.collections),
      ...(DOCS_KEEPER_REVISION.actions ?? []).map((action) => action.params),
    ];
    for (const schema of schemas) {
      for (const keyword of schemaKeywords(schema)) {
        expect(SERVER_SCHEMA_KEYWORDS).toContain(keyword);
      }
    }
  });

  it("fits the server's limits", () => {
    expect(new TextEncoder().encode(DOCS_KEEPER_HTML).length).toBeLessThanOrEqual(1024 * 1024);
    expect(new TextEncoder().encode(DOCS_KEEPER_REVISION.guide ?? "").length).toBeLessThanOrEqual(
      16 * 1024,
    );
    expect(Object.keys(DOCS_KEEPER_REVISION.collections).length).toBeLessThanOrEqual(16);
    expect(DOCS_KEEPER_REVISION.actions?.length).toBeLessThanOrEqual(16);
    expect(DOCS_KEEPER_REVISION.constraints?.length).toBeLessThanOrEqual(16);
    expect(jsonBytes(DOCS_KEEPER_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    for (const action of DOCS_KEEPER_REVISION.actions ?? []) {
      expect(action.description.length).toBeLessThanOrEqual(2000);
    }
  });

  // A steady-state configuration guard, not a rolling-window maximum: it omits the poll a
  // recreated watch fires at once and continuation bursts that cross a minute boundary.
  it("keeps its steady-state polling within the space bridge's request budget", () => {
    const P = DOCS_KEEPER_POLLING;
    const perMinute = (ms: number) => Math.ceil(60000 / ms);
    // Five collections: the keeper record on the fast poll, three steady, one rare.
    const firstPages =
      perMinute(P.fastPollMs) + 3 * perMinute(P.steadyPollMs) + perMinute(P.rarePollMs);
    // Walks derive from walkEveryMs; each walk reads at most maxExtraPages continuation pages.
    const walkPages = 5 * P.maxExtraPages * (60000 / P.walkEveryMs);
    // The server allows MAX_OPEN_ACTIONS (10) open actions; the kit watches them in batches of
    // trackIdsPerWatch at trackPollMs, plus its general progress watch.
    const trackWatches = Math.ceil(10 / P.trackIdsPerWatch);
    const progress = perMinute(P.progressPollMs) + trackWatches * perMinute(P.trackPollMs);
    const worstCase = firstPages + walkPages + progress;
    expect(worstCase).toBeLessThanOrEqual(P.budgetPerMinute);
    // The page must actually run these options, not just the constants.
    expect(DOCS_KEEPER_HTML).toContain(`walkEveryMs: ${P.walkEveryMs}`);
    expect(DOCS_KEEPER_HTML).toContain(`intervalMs: index === 0 ? ${P.fastPollMs}`);
    expect(DOCS_KEEPER_HTML).toContain(`walkDelayMs: index * ${P.walkDelayStepMs}`);
  });

  it("declares every action the page requests", () => {
    const requested = new Set(
      [...DOCS_KEEPER_HTML.matchAll(/\bact\([^,]+, "([a-z_]+)"/g)].map((match) => match[1]),
    );
    expect([...requested].sort()).toEqual(
      DOCS_KEEPER_REVISION.actions?.map((action) => action.name).sort(),
    );
  });

  it("keeps one keeper per space and caps open work with where constraints", () => {
    const constraints = DOCS_KEEPER_REVISION.constraints ?? [];
    expect(constraints).toContainEqual(
      expect.objectContaining({
        name: "one_keeper",
        kind: "max_records",
        collection: "keepers",
        max: 1,
      }),
    );
    const where = (name: string) =>
      (constraints.find((rule) => rule.name === name) as { where?: Record<string, unknown> })
        ?.where;
    expect(where("open_items")).toEqual({ open: true });
    expect(where("open_doc_prs")).toEqual({ pr_open: true });
    expect(where("open_drifts")).toEqual({ open: true });
    expect(where("open_suggestions")).toEqual({ status: "open" });
    // Drift fix PRs count against the same cap family as item doc PRs.
    const driftRules = DOCS_KEEPER_REVISION.constraints ?? [];
    expect(driftRules).toContainEqual(
      expect.objectContaining({
        name: "open_drift_prs",
        kind: "max_records",
        collection: "drifts",
        max: 8,
        where: { pr_open: true },
      }),
    );
    expect(DOCS_KEEPER_DRIFT_SCHEMA.properties.pr_open).toEqual({ type: "boolean" });
    expect(DOCS_KEEPER_DRIFT_SCHEMA.required).toContain("pr_open");
    const plan = (
      DOCS_KEEPER_REVISION.collections.keepers as { properties: Record<string, unknown> }
    ).properties.plan as { properties: Record<string, unknown> };
    expect((plan.properties as Record<string, unknown>).open_pr_cap).toEqual({
      type: "number",
      minimum: 1,
      maximum: 8,
    });
    const maxOf = (name: string) =>
      (constraints.find((rule) => rule.name === name) as { max?: number } | undefined)?.max;
    const limits: [string, number][] = [
      ["open_suggestions", 30],
      ["retained_suggestions", 100],
      ["open_items", 30],
      ["open_doc_prs", 8],
      ["open_drift_prs", 8],
      ["open_drifts", 30],
      ["retained_items", 150],
      ["retained_drifts", 100],
    ];
    for (const [name, max] of limits) {
      expect(maxOf(name)).toBe(max);
      expect(constraints.find((rule) => rule.name === name)).toEqual(
        expect.objectContaining({ kind: "max_records" }),
      );
    }
    expect(DOCS_KEEPER_ITEM_SCHEMA.properties.open).toEqual({ type: "boolean" });
    expect(DOCS_KEEPER_ITEM_SCHEMA.properties.pr_open).toEqual({ type: "boolean" });
    expect(DOCS_KEEPER_ITEM_SCHEMA.required).toContain("open");
    expect(DOCS_KEEPER_ITEM_SCHEMA.required).toContain("pr_open");
    const planSchema = (
      DOCS_KEEPER_REVISION.collections.keepers as { properties: Record<string, unknown> }
    ).properties.plan as { properties: Record<string, unknown> };
    expect((planSchema.properties as Record<string, unknown>).cadence_interval_s).toEqual({
      type: "number",
      minimum: 120,
      maximum: 1000000,
    });
  });

  // Schema shape and instruction text are separate contracts; one test each.
  it("binds go and plan feedback schemas to the keeper and plan revision", () => {
    const action = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === "start_keeper");
    const properties = action?.params?.properties as Record<string, unknown>;
    expect(properties.keeper_id).toEqual({ type: "string", minLength: 1, maxLength: 100 });
    expect(properties.plan_revision).toEqual({ type: "number", minimum: 1 });
    for (const name of ["evaluate_target", "revise_plan", "start_keeper"]) {
      const params = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === name)?.params;
      expect((params?.properties as Record<string, unknown> | undefined)?.request_id).toEqual({
        type: "string",
        minLength: 1,
        maxLength: 100,
      });
      expect(params?.required ?? []).not.toContain("request_id");
    }
    expect(action?.params?.required ?? []).not.toContain("keeper_id");
    expect(action?.params?.required ?? []).not.toContain("plan_revision");
  });

  it("states the planning refusal and dismissal instructions", () => {
    const action = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === "start_keeper");
    expect(action?.description).toMatch(
      /params\.keeper_id and params\.plan_revision[^.]*does not match/,
    );
    expect(action?.description).toMatch(/plan changed[^.]*review/i);
    expect(action?.description).toMatch(/ifVersion/);
    const revise = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === "revise_plan");
    expect(revise?.description).toMatch(/keeper_id or params\.plan_revision[^.]*does not match/);
    expect(revise?.description).toMatch(/conflict re-read and re-check the binding and the stage/);
    // An answer for a dismissed or finished record must do no work.
    const respond = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === "respond_to_task");
    expect(respond?.description).toMatch(
      /If its item or drift is dismissed[^.]*finished[^.]*do no work[^.]*record was dismissed/,
    );
    const guideText = DOCS_KEEPER_REVISION.guide ?? "";
    expect(guideText).toMatch(
      /Dismissing a record withdraws its open questions and approvals; nothing waits on a dismissed record/,
    );
    expect(guideText).toMatch(
      /skips its unanswered, `todo` and `running` tasks \(`skipped`, "withdrawn: its record was dismissed"\)/,
    );
    expect(guideText).toMatch(
      /Hidden and refused: do no work for a question whose item or drift is dismissed, finished, or unlinked by retention/,
    );
    expect(guideText).toMatch(/never deletes one with a waiting task/);
    // A delayed planning request must refuse once the keeper is past planning.
    const evaluate = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === "evaluate_target");
    for (const text of [evaluate?.description ?? "", revise?.description ?? ""]) {
      expect(text).toMatch(/stage has moved past planning/);
      expect(text).toMatch(/already running; pause or stop it first/);
    }
    expect(evaluate?.description).toMatch(
      /Re-check the stage after any conditional-write conflict/,
    );
    const guide = DOCS_KEEPER_REVISION.guide ?? "";
    expect(guide).toMatch(
      /A delayed `evaluate_target` or `revise_plan` re-checks the stage after reading/,
    );
    expect(guide).toMatch(
      /past planning, change nothing and report `done` that it is already running/,
    );
  });

  it("has the space session own the pass schedule and the hourly stall check", () => {
    const guide = DOCS_KEEPER_REVISION.guide ?? "";
    const schedules = guide.slice(
      guide.indexOf("## Schedules and stalls"),
      guide.indexOf("## Checking for stalls"),
    );
    expect(schedules).toMatch(/sys_timer_set using the plan's `cadence_interval_s`, `repeat` true/);
    expect(schedules).toMatch(/never to the loop/);
    expect(schedules).toMatch(/refuses the interval \(under 120 or over 1,000,000 seconds\)/);
    expect(schedules).toMatch(/do not pretend a schedule exists/);
    expect(schedules).toMatch(/cancel both timers \(sys_timer_cancel\) and clear both timer IDs/);
    // Generic stall-check wording is covered by the shared kit's tests.
    const start = DOCS_KEEPER_REVISION.actions?.find((action) => action.name === "start_keeper");
    expect(start?.description).toMatch(/in this session and not the loop session, set both timers/);
    const control = DOCS_KEEPER_REVISION.actions?.find(
      (action) => action.name === "control_keeper",
    );
    expect(control?.description).toMatch(/Pause and stop cancel both timers/);
    expect(control?.description).toMatch(/resume sets them again/);
    expect(DOCS_KEEPER_KEEPER_SCHEMA.properties.schedule_timer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
    expect(DOCS_KEEPER_KEEPER_SCHEMA.properties.stall_timer_id).toEqual({
      type: "string",
      minLength: 1,
      maxLength: 100,
    });
  });

  it("adopts copied keepers without touching the original loop or timers", () => {
    const guide = DOCS_KEEPER_REVISION.guide ?? "";
    const action = (name: string) =>
      DOCS_KEEPER_REVISION.actions?.find((entry) => entry.name === name)?.description ?? "";
    expect(DOCS_KEEPER_KEEPER_SCHEMA.properties.owner_space_id).toEqual({
      type: "string",
      maxLength: 100,
    });
    expect(action("start_keeper")).toMatch(/owner_space_id[^.]*this space/i);
    for (const name of ["respond_to_task", "control_keeper", "run_pass"]) {
      expect(action(name)).toMatch(/owner_space_id[^.]*differs[^.]*adopt/i);
    }
    expect(guide).toMatch(/owner_space_id[^.]*differs[^.]*copied/i);
    expect(guide).toMatch(
      /clear `schedule_timer_id` and `stall_timer_id` without calling sys_timer_cancel/i,
    );
    expect(guide).toMatch(/never message the source's loop/i);
    expect(guide).toMatch(
      /repair copied tasks with `if_version`[^.]*clear their source `session_id`/i,
    );
    expect(guide).toMatch(/owner_session_id[^.]*owner_space_id[^.]*using `if_version`/i);
    expect(guide).toMatch(/`active`[^.]*`paused`[^.]*feedback[^.]*status_note/i);
    expect(guide).toMatch(/`merge`[^.]*doc pull request[^.]*`blocked`[^.]*`ask`[^.]*options/i);
    expect(guide).toMatch(/same space[^.]*non-owner[^.]*refuse/i);
    // Every copied open PR gets a decision, and the adopted copy stays paused until Resume.
    expect(guide).toMatch(
      /Every open doc pull request on a copied item or drift needs the same decision[^.]*`note`/,
    );
    expect(guide).toMatch(/The adopted copy stays `paused`; a pass runs only after Resume/);
    // The prescribed decision lands in `note`, which the drift schema declares and bounds.
    expect(DOCS_KEEPER_DRIFT_SCHEMA.properties.note).toEqual({ type: "string", maxLength: 500 });
  });

  it("drives each doc PR to merge-ready and waits for approval before merging", () => {
    const guide = DOCS_KEEPER_REVISION.guide ?? "";
    const pass = guide.slice(guide.indexOf("## Running a pass"), guide.indexOf("## Drift sweeps"));
    expect(pass).toMatch(/not done when it is opened/);
    expect(pass).toMatch(/address review comments/);
    expect(pass).toMatch(/Merging waits for the person/);
    expect(pass).toMatch(/needs_approval[^.]*kind `merge`/);
    expect(pass).toMatch(/advance the checkpoint over it/);
    expect(pass).toMatch(/Never mark an item `merged`[^.]*while its doc pull request is unmerged/);
    expect(pass).toMatch(/never merge without an approved `merge` task/);
    // Ingestion is oldest-first in bounded batches, and the checkpoint advances per batch, so
    // finished history behind it can be trimmed: a backlog of 151 no-change pull requests is
    // ingested in batches within the 150-record cap, the checkpoint moves over each finished
    // batch, and trimming behind it reclaims the slots — nothing stalls and no PR is skipped.
    expect(pass).toMatch(/oldest first/);
    expect(pass).toMatch(/bounded batch/);
    expect(pass).toMatch(/past `checking`, advance the checkpoint over it/);
    expect(pass).toMatch(/Oldest first keeps finished history trimmable, so the caps never stall/);
    expect(guide).toMatch(/Work oldest first, in batches sized to the caps/);
    expect(guide).toMatch(
      /never one newer than the checkpoint or one that still has a waiting task/,
    );
    const start = DOCS_KEEPER_REVISION.actions?.find((action) => action.name === "start_keeper");
    expect(start?.description).toMatch(
      /A doc pull request is done only once it is reviewed, green and merged/,
    );
    const runPass = DOCS_KEEPER_REVISION.actions?.find((action) => action.name === "run_pass");
    expect(runPass?.description).toMatch(
      /asks with a `merge` `needs_approval` task before merging/,
    );
    expect(runPass?.description).toMatch(/open_pr_cap/);
  });
});
