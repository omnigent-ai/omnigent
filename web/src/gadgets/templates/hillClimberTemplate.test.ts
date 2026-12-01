import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import {
  HILL_CLIMBER_CLIMBS_COLLECTION,
  HILL_CLIMBER_HTML,
  HILL_CLIMBER_REVISION,
} from "./hillClimberTemplate";
import {
  SERVER_SCHEMA_KEYWORDS,
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  type TemplateListener,
} from "./templateTestKit";

const COLLECTIONS = ["climbs", "suggestions", "hypotheses", "tasks", "series"] as const;
type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;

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
    new Error("Omnigent runs an action only right after a click in the gadget."),
    {
      code: "PERMISSION_DENIED",
    },
  );
}

function startClimber({
  preview = false,
  refuseRequests = false,
}: {
  preview?: boolean;
  /** Every action request is refused, as when the click that sent it was too long ago. */
  refuseRequests?: boolean;
} = {}) {
  const { listeners, writes, collection } = recordingCollections();
  let actionListener: TemplateListener | null = null;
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
      request: (action: string, params: unknown) => {
        requests.push({ action, params, writesBefore: writes.length });
        if (refuseRequests) return Promise.reject(gateRefusal());
        return Promise.resolve({ actionId: `a${requests.length}`, delivery: "sent" });
      },
      watch: (listener: TemplateListener) => {
        actionListener = listener;
        return { dispose: () => undefined, refresh: () => undefined };
      },
    },
  };
  bootTemplatePage(HILL_CLIMBER_HTML, client);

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
      items: requests.map((request, index) => ({
        id: `a${index + 1}`,
        action: request.action,
        params: request.params,
        status: "done",
      })),
    });
  return {
    load,
    writes,
    requests,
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
    expect(writes).toHaveLength(0);
    button("Scan recent sessions")?.click();
    expect(requests).toEqual([{ action: "scan_sessions", params: {}, writesBefore: 0 }]);
  });

  it("climbs a picked suggestion: creates the one climb, then requests its evaluation", async () => {
    const { load, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { g1: SUGGESTION } });

    await waitFor(() => expect(button("Climb this")).toBeDefined());
    button("Climb this")?.click();

    await waitFor(() => expect(writes).toHaveLength(2));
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
    expect(requests).toEqual([{ action: "evaluate_climb", params: {}, writesBefore: 1 }]);
    expect(writes[1]).toMatchObject({
      collection: "suggestions",
      op: "replace",
      id: "g1",
      value: { status: "picked" },
    });
  });

  it("sends Go before it saves the Go note", async () => {
    const { load, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: PLANNED } });

    await waitFor(() => expect(button("Go: start climbing")).toBeDefined());
    button("Go: start climbing")?.click();

    expect(requests).toEqual([{ action: "start_climb", params: {}, writesBefore: 0 }]);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "climbs",
      op: "replace",
      value: { feedback: [{ kind: "go", text: "Go", by: "viewer@example.com" }] },
    });
  });

  it("saves nothing when the host refuses a request, and asks for a fresh click", async () => {
    const { load, writes, requests, ready } = startClimber({ refuseRequests: true });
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
      { feedback: "Use 5 runs, not 3" },
      { feedback: "Use 5 runs, not 3" },
    ]);
    // The second, identical note was not appended.
    expect(writes).toHaveLength(1);
  });

  it("answers a task waiting on the person, then records the answer on the task", async () => {
    const { load, writes, requests, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ climbs: { c1: CLIMBING }, tasks: { t1: WAITING_TASK } });

    await waitFor(() => expect(document.body.textContent).toContain("Waiting on you (1)"));
    expect(document.body.textContent).toContain("Deploy branch fast-tests to staging?");
    button("Approve")?.click();

    expect(requests).toEqual([
      {
        action: "respond_to_task",
        params: { task_id: "t1", decision: "approve", text: "" },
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

  it("puts a discarded target's suggestion back on the list", async () => {
    const { load, writes, ready } = startClimber();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      climbs: { c1: PLANNED },
      suggestions: { g1: { ...SUGGESTION, status: "picked" } },
    });

    await waitFor(() => expect(button("Pick a different target")).toBeDefined());
    button("Pick a different target")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();

    await waitFor(() => expect(document.body.textContent).toContain("What should get better?"));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "suggestions",
      id: "g1",
      value: { status: "open" },
    });
  });

  it("shows an example climb in a template preview, with its controls off", async () => {
    const { load, writes, ready } = startClimber({ preview: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load();

    await waitFor(() => expect(document.body.textContent).toContain("Example climb."));
    expect(document.body.textContent).toContain("Waiting on you (2)");
    expect(button("Approve")?.disabled).toBe(true);
    expect(button("Pause")?.disabled).toBe(true);
    expect(writes).toHaveLength(0);
  });
});

describe("hill climber revision", () => {
  it("submits nothing through a form, which the sandboxed frame would drop", () => {
    expect(HILL_CLIMBER_HTML).not.toMatch(/<form[\s>]/);
  });

  it("uses only schema keywords the server accepts", () => {
    for (const schema of Object.values(HILL_CLIMBER_REVISION.collections)) {
      for (const keyword of schemaKeywords(schema)) {
        expect(SERVER_SCHEMA_KEYWORDS).toContain(keyword);
      }
    }
  });

  it("fits the server's limits", () => {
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

  it("keeps one climb per gadget", () => {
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
