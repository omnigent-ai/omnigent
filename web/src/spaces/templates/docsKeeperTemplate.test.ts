import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  DOCS_KEEPER_HTML,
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
  const { listeners, writes, collection: rawCollection } = recordingCollections();
  const deleted = new Set<string>();
  let revision = 1;
  const collection = (name: string) => {
    const inner = rawCollection(name);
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
      create: (value: unknown, options: { id?: string; idempotencyKey?: string } = {}) =>
        createHook ? createHook(name, value, options, inner.create) : inner.create(value, options),
      replace: checkedReplace,
      get: (id: string) => (deleted.has(name + "/" + id) ? Promise.resolve(null) : inner.get(id)),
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
      watch: () => ({ dispose: () => undefined, refresh: () => undefined }),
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
  return {
    load,
    writes,
    requests,
    listeners,
    collection,
    ready: () => COLLECTIONS.every((name) => listeners[name] !== undefined),
  };
}

const button = (label: string) =>
  [...document.querySelectorAll("button")].find(
    (candidate) => candidate.textContent?.trim() === label,
  ) as HTMLButtonElement | undefined;

const byId = (elementId: string) => document.getElementById(elementId) as HTMLElement;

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

  it("shows the running queue and requests a pass and a drift sweep when asked", async () => {
    const { load, requests, ready } = startKeeper();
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
    // With the record back as displayed, dismissing the same item goes through.
    await collection("items").replace("i2", ITEM_DRAFTING);
    button("Dismiss")?.click(); // reopen the confirmation
    await waitFor(() => expect(document.body.textContent).toContain("Dismiss this item?"));
    const allowed = writes.length;
    button("Dismiss")?.click(); // confirm
    await waitFor(() => expect(writes.length).toBe(allowed + 1));
    expect(writes[allowed]).toMatchObject({
      collection: "items",
      id: "i2",
      value: { status: "dismissed", open: false, pr_open: false },
    });
  });

  it("blocks dismissing an item while its merge approval is unsent or unresolved", async () => {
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
    // While the approval request is still in flight, its question-scoped lock holds Dismiss off.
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

  it("renders a planned keeper's Docs set card without [object placeholders", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ keepers: { k1: PLANNED } });
    await waitFor(() => expect(document.body.textContent).toContain("Docs set"));
    expect(document.body.textContent).toContain("One per source PR, at most 5 open");
    expect(document.body.textContent).not.toContain("[object");
    expect(document.body.textContent).toContain("A pass every day");
    expect(document.body.textContent).toContain("Every day");
    expect(document.body.textContent).not.toContain("1 day");
  });

  it("bounds the pass cadence to the timer limit", async () => {
    const plan = (
      DOCS_KEEPER_REVISION.collections.keepers as { properties: Record<string, unknown> }
    ).properties.plan as { properties: Record<string, unknown> };
    expect((plan.properties as Record<string, unknown>).cadence_interval_s).toEqual({
      type: "number",
      minimum: 120,
      maximum: 1000000,
    });
    // At the ceiling the plan still renders; one second over it renders no schedule.
    const atLimit = startKeeper();
    await waitFor(() => expect(atLimit.ready()).toBe(true));
    await atLimit.load({
      keepers: { k1: { ...PLANNED, plan: { ...PLANNED.plan, cadence_interval_s: 1000000 } } },
    });
    await waitFor(() =>
      expect(document.body.textContent).toContain("A pass every 1000000 seconds"),
    );
    document.body.replaceChildren();
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });
    const overLimit = startKeeper();
    await waitFor(() => expect(overLimit.ready()).toBe(true));
    await overLimit.load({
      keepers: { k1: { ...PLANNED, plan: { ...PLANNED.plan, cadence_interval_s: 1000001 } } },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Docs set"));
    expect(document.body.textContent).not.toContain("A pass every");
  });

  it("names sub-day cadences in natural units", async () => {
    const { load, ready } = startKeeper();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      keepers: {
        k1: { ...PLANNED, plan: { ...PLANNED.plan, cadence_interval_s: 43200 } },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Every 12 hours"));
    expect(document.body.textContent).toContain("A pass every 12 hours");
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
    expect(jsonBytes(DOCS_KEEPER_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    for (const action of DOCS_KEEPER_REVISION.actions ?? []) {
      expect(action.description.length).toBeLessThanOrEqual(2000);
    }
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
    const plan = (
      DOCS_KEEPER_REVISION.collections.keepers as { properties: Record<string, unknown> }
    ).properties.plan as { properties: Record<string, unknown> };
    expect((plan.properties as Record<string, unknown>).open_pr_cap).toEqual({
      type: "number",
      minimum: 1,
      maximum: 8,
    });
    for (const name of [
      "open_items",
      "open_doc_prs",
      "open_drifts",
      "retained_items",
      "retained_drifts",
    ]) {
      expect(constraints.find((rule) => rule.name === name)).toEqual(
        expect.objectContaining({ kind: "max_records" }),
      );
    }
    expect(DOCS_KEEPER_ITEM_SCHEMA.properties.open).toEqual({ type: "boolean" });
    expect(DOCS_KEEPER_ITEM_SCHEMA.properties.pr_open).toEqual({ type: "boolean" });
    expect(DOCS_KEEPER_ITEM_SCHEMA.required).toContain("open");
    expect(DOCS_KEEPER_ITEM_SCHEMA.required).toContain("pr_open");
  });

  it("binds go and plan feedback to the keeper and plan revision", () => {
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
    expect(action?.description).toMatch(
      /params\.keeper_id and params\.plan_revision[^.]*does not match/,
    );
    expect(action?.description).toMatch(/plan changed[^.]*review/i);
    expect(action?.description).toMatch(/ifVersion/);
    const revise = DOCS_KEEPER_REVISION.actions?.find((item) => item.name === "revise_plan");
    expect(revise?.description).toMatch(/keeper_id or params\.plan_revision[^.]*does not match/);
    expect(revise?.description).toMatch(/conflict re-read and re-check the binding/);
  });

  it("has the space session own the pass schedule and the hourly stall check", () => {
    const guide = DOCS_KEEPER_REVISION.guide ?? "";
    const schedules = guide.slice(
      guide.indexOf("## Schedules and stalls"),
      guide.indexOf("## Checking for stalls"),
    );
    expect(schedules).toMatch(/sys_timer_set using the plan's `cadence_interval_s`, `repeat` true/);
    expect(schedules).toMatch(/never to the loop/);
    expect(schedules).toMatch(/refuses the interval \(under 120 seconds\)/);
    expect(schedules).toMatch(/do not pretend a schedule exists/);
    expect(schedules).toMatch(/cancel both timers \(sys_timer_cancel\) and clear both timer IDs/);
    const stall = guide.slice(
      guide.indexOf("## Checking for stalls"),
      guide.indexOf("## Working in parallel"),
    );
    expect(stall).toMatch(/sys_timer_set with `seconds` 3600, `repeat` true/);
    expect(stall).toMatch(/the loop session must not own it/);
    expect(stall).toMatch(/paused, stopped or done[^.]*cancel the timer/);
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
  });

  it("drives each doc PR to merge-ready and waits for approval before merging", () => {
    const guide = DOCS_KEEPER_REVISION.guide ?? "";
    const pass = guide.slice(guide.indexOf("## Running a pass"), guide.indexOf("## Drift sweeps"));
    expect(pass).toMatch(/not done when it is opened/);
    expect(pass).toMatch(/address review comments/);
    expect(pass).toMatch(/Merging waits for the person/);
    expect(pass).toMatch(/needs_approval[^.]*kind `merge`/);
    expect(pass).toMatch(/Advance the `checkpoint` only/);
    expect(pass).toMatch(/Never mark an item `merged`[^.]*while its doc pull request is unmerged/);
    expect(pass).toMatch(/never merge without an approved `merge` task/);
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
