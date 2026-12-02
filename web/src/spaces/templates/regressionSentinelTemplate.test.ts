import { createHash } from "node:crypto";

import { waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  REGRESSION_SENTINEL_GUIDE,
  REGRESSION_SENTINEL_HTML,
  REGRESSION_SENTINEL_REVISION,
} from "./regressionSentinelTemplate";
import {
  bootTemplatePage,
  jsonBytes,
  recordingCollections,
  schemaKeywords,
  SERVER_SCHEMA_KEYWORDS,
  type TemplateDoc,
  type TemplateListener,
} from "./templateTestKit";
import { spaceTemplate } from "./spaceTemplates";
import { SPACE_KIT_HELPERS } from "./templateKit";

const COLLECTIONS = ["sentinels", "suggestions", "regressions", "tasks", "series"] as const;
const PLANNED = {
  title: "Build time",
  stage: "planned",
  metric: { name: "Build time", unit: "s", baseline: 60, threshold: 66, direction: "lower" },
  plan: { revision: 1, summary: "Measure every hour", interval_s: 3600 },
};
const WAITING = {
  sentinel_id: "m1",
  title: "Approve merge",
  kind: "merge",
  status: "needs_approval",
  ask: "Merge the fix?",
  asked_at: "2026-01-01T00:00:00Z",
};

type Records = Partial<Record<(typeof COLLECTIONS)[number], Record<string, unknown>>>;
function startSentinel({
  preview = false,
  request,
  createHook,
  replaceHook,
  resizeObserver = false,
  capturePolling = false,
  can = () => true,
}: {
  preview?: boolean;
  resizeObserver?: boolean;
  capturePolling?: boolean;
  can?: (permission: string) => boolean;
  request?: (
    action: string,
    params: unknown,
    options?: { idempotencyKey?: string },
  ) => Promise<{ actionId: string }>;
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
    options: { ifVersion?: string } | undefined,
    replace: (id: string, value: unknown) => Promise<TemplateDoc>,
  ) => Promise<TemplateDoc>;
} = {}) {
  const { listeners, writes, pages, failing, collection: raw } = recordingCollections();
  const requests: {
    action: string;
    params: unknown;
    options?: { idempotencyKey?: string };
    writesBefore: number;
  }[] = [];
  const progress: TemplateListener[] = [];
  const actionWatches: {
    options: { intervalMs: number; actionIds?: string[] };
    disposed: boolean;
  }[] = [];
  const collection = (name: string) => {
    const inner = raw(name);
    return {
      ...inner,
      create: (value: unknown, options: { id?: string; idempotencyKey?: string } = {}) =>
        createHook ? createHook(name, value, options, inner.create) : inner.create(value, options),
      replace: (id: string, value: unknown, options?: { ifVersion?: string }) =>
        replaceHook
          ? replaceHook(name, id, value, options, inner.replace)
          : inner.replace(id, value),
    };
  };
  let html = resizeObserver
    ? REGRESSION_SENTINEL_HTML.replace(
        "<script>",
        "<script>window.ResizeObserver = class { constructor(cb) { document.__chartResize = cb; } observe(node) { document.__chartObserved = node; } disconnect() {} };",
      )
    : REGRESSION_SENTINEL_HTML;
  if (capturePolling) {
    const watchAnchor = "  function append(node, children) {";
    const requestAnchor =
      "  function request(key, name, params, after, original, taskQuestionValue) {";
    if (!html.includes(watchAnchor) || !html.includes(requestAnchor))
      throw new Error("Polling instrumentation anchors not found");
    html = html.replace(
      watchAnchor,
      "  document.__pollWatches = []; const originalWatch = pagination.watchEveryPage; pagination.watchEveryPage = (collection, handler, options) => { document.__pollWatches.push(options); return originalWatch(collection, handler, options); };\n" +
        watchAnchor,
    );
    html = html.replace(
      requestAnchor,
      "  document.__sentinelTrack = tools.track;\n" + requestAnchor,
    );
  }
  bootTemplatePage(html, {
    context: {
      app: { id: "app1", name: "Sentinel" },
      viewer: { displayName: "viewer@example.com" },
      preview,
    },
    can,
    ui: { colorScheme: "light" },
    data: { collection },
    navigation: { openSession: () => Promise.resolve({ opened: true }) },
    agent: {
      request: (action: string, params: unknown, options?: { idempotencyKey?: string }) => {
        requests.push({ action, params, options, writesBefore: writes.length });
        return request
          ? request(action, params, options)
          : Promise.resolve({ actionId: `a${requests.length}` });
      },
      watch: (
        listener: TemplateListener,
        options: { intervalMs: number; actionIds?: string[] },
      ) => {
        progress.push(listener);
        const watch = { options, disposed: false };
        actionWatches.push(watch);
        return {
          dispose: () => {
            watch.disposed = true;
          },
        };
      },
    },
  });
  const load = async (records: Records = {}) => {
    const all = await Promise.all(
      COLLECTIONS.map((name) =>
        Promise.all(
          Object.entries(records[name] ?? {}).map(([recordId, value]) =>
            collection(name).create(value, { id: recordId }),
          ),
        ),
      ),
    );
    writes.splice(0);
    COLLECTIONS.forEach((name, index) =>
      listeners[name]?.({ status: "live", items: all[index], nextCursor: null } as never),
    );
  };
  return {
    requests,
    writes,
    progress,
    actionWatches,
    load,
    listeners,
    pages,
    failing,
    collection,
    ready: () => COLLECTIONS.every((name) => listeners[name]),
  };
}
const button = (label: string) =>
  [...document.querySelectorAll("button")].find((item) => item.textContent?.trim() === label) as
    HTMLButtonElement | undefined;
function typeInto(selector: string, value: string) {
  const field = document.querySelector(selector) as HTMLTextAreaElement;
  field.value = value;
  field.dispatchEvent(new Event("input"));
}
afterEach(async () => {
  document.body.replaceChildren();
  // Let a queued render see that its page has been removed.
  await new Promise<void>((resolve) => {
    setTimeout(resolve, 30);
  });
  vi.restoreAllMocks();
  delete (document as Document & { __chartResize?: () => void }).__chartResize;
  delete (document as Document & { __chartObserved?: Element }).__chartObserved;
  delete (document as Document & { __pollWatches?: unknown }).__pollWatches;
  delete (document as Document & { __sentinelTrack?: unknown }).__sentinelTrack;
});

describe("Regression sentinel", () => {
  it("registers a bounded revision with declared actions and reference constraints", () => {
    expect(spaceTemplate("regression-sentinel")?.revision).toBe(REGRESSION_SENTINEL_REVISION);
    expect(REGRESSION_SENTINEL_REVISION.capabilities).not.toContain("sessions.read");
    expect(new TextEncoder().encode(REGRESSION_SENTINEL_HTML).length).toBeLessThanOrEqual(
      1024 * 1024,
    );
    expect(new TextEncoder().encode(REGRESSION_SENTINEL_GUIDE).length).toBeLessThanOrEqual(
      16 * 1024,
    );
    expect(jsonBytes(REGRESSION_SENTINEL_REVISION.collections)).toBeLessThanOrEqual(16 * 1024);
    expect(REGRESSION_SENTINEL_REVISION.actions?.length).toBeLessThanOrEqual(16);
    for (const action of REGRESSION_SENTINEL_REVISION.actions ?? [])
      expect(action.description.length).toBeLessThanOrEqual(2000);
    for (const schema of [
      ...Object.values(REGRESSION_SENTINEL_REVISION.collections),
      ...(REGRESSION_SENTINEL_REVISION.actions ?? []).map((action) => action.params),
    ]) {
      for (const keyword of schemaKeywords(schema))
        expect(SERVER_SCHEMA_KEYWORDS.has(keyword)).toBe(true);
    }
    expect(REGRESSION_SENTINEL_REVISION.constraints).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ kind: "max_records", collection: "sentinels", max: 1 }),
        expect.objectContaining({
          kind: "max_records",
          collection: "suggestions",
          where: { status: "open" },
        }),
        expect.objectContaining({
          kind: "reference",
          collection: "tasks",
          target: "sentinels",
          on_delete: "cascade",
        }),
      ]),
    );
    expect(REGRESSION_SENTINEL_REVISION.actions?.map((action) => action.name)).toEqual([
      "scan_metrics",
      "evaluate_metric",
      "revise_plan",
      "start_guard",
      "control_guard",
      "measure_now",
      "respond_to_task",
    ]);
    const requested = new Set(
      [...REGRESSION_SENTINEL_HTML.matchAll(/\brequest\([^,]+, "([a-z_]+)"/g)].map(
        (match) => match[1],
      ),
    );
    expect([...requested].sort()).toEqual(
      REGRESSION_SENTINEL_REVISION.actions?.map((action) => action.name).sort(),
    );
  });

  it("keeps its steady-state polling within the space bridge's request budget", async () => {
    // Steady-state guard: excludes immediate watch recreation and bursts crossing a window boundary.
    const { ready, load, actionWatches } = startSentinel({ capturePolling: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    const page = document as Document & {
      __pollWatches: { intervalMs: number; walkEveryMs: number; walkDelayMs: number }[];
      __sentinelTrack: (id: string) => void;
    };
    expect(page.__pollWatches).toHaveLength(5);
    expect(page.__pollWatches[0].intervalMs).toBe(3000);
    expect(new Set(page.__pollWatches.map((options) => options.walkDelayMs)).size).toBe(5);
    for (let index = 0; index < 60; index++) page.__sentinelTrack("pending-" + index);
    const active = actionWatches.filter((watch) => !watch.disposed);
    expect(active.filter((watch) => watch.options.actionIds)).toHaveLength(3);
    expect(
      active
        .filter((watch) => watch.options.actionIds)
        .every((watch) => watch.options.actionIds!.length <= 20),
    ).toBe(true);
    const { MAX_EXTRA_PAGES } = new Function(
      `${SPACE_KIT_HELPERS}; return { MAX_EXTRA_PAGES };`,
    )() as { MAX_EXTRA_PAGES: number };
    expect(active.filter((watch) => !watch.options.actionIds)).toHaveLength(1);
    const collectionRequests = page.__pollWatches.reduce(
      (total, options) =>
        total +
        Math.ceil(60000 / options.intervalMs) +
        MAX_EXTRA_PAGES * Math.ceil(60000 / options.walkEveryMs),
      0,
    );
    const fastestProgressInterval = Math.min(...active.map((watch) => watch.options.intervalMs));
    const actionRequests = active.length * Math.ceil(60000 / fastestProgressInterval);
    expect(collectionRequests + actionRequests).toBeLessThanOrEqual(180);
  });

  it("waits for action progress rather than opening more watch batches", async () => {
    const { ready, load, progress, requests } = startSentinel({ capturePolling: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    const page = document as Document & { __sentinelTrack: (id: string) => void };
    for (let index = 0; index < 60; index++) page.__sentinelTrack("pending-" + index);
    await waitFor(() => expect(button("Find metrics")).toBeDefined());
    button("Find metrics")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Wait for action progress before requesting more work.",
      ),
    );
    expect(requests).toHaveLength(0);
    progress[0]({
      status: "live",
      items: [{ id: "pending-0", action: "respond_to_task", status: "done" }],
    });
    await waitFor(() => expect(button("Find metrics")?.disabled).toBe(false));
    button("Find metrics")?.click();
    expect(requests).toHaveLength(1);
  });

  it("retains an uncertain retry while action progress slots are full", async () => {
    let count = 0;
    const { ready, load, listeners, progress, requests } = startSentinel({
      capturePolling: true,
      request: () =>
        ++count === 1
          ? Promise.reject(
              Object.assign(new Error("timeout"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "scan-op",
              }),
            )
          : Promise.resolve({ actionId: "accepted" }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Find metrics")).toBeDefined());
    button("Find metrics")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const page = document as Document & { __sentinelTrack: (id: string) => void };
    for (let index = 0; index < 60; index++) page.__sentinelTrack("pending-" + index);
    listeners.series?.({ status: "live", items: [], nextCursor: null } as never);
    await waitFor(() => expect(button("Retry")?.disabled).toBe(true));
    expect(document.body.textContent).toContain("Wait for action progress before retrying.");
    progress[0]({
      status: "live",
      items: [{ id: "pending-0", action: "respond_to_task", status: "done" }],
    });
    await waitFor(() => expect(button("Retry")?.disabled).toBe(false));
    button("Retry")?.click();
    expect(requests).toHaveLength(2);
    expect(requests[1].options).toEqual({ idempotencyKey: "scan-op" });
  });

  it("reserves a watch slot for each in-flight action request", async () => {
    const { ready, load, requests } = startSentinel({
      capturePolling: true,
      request: () => new Promise(() => {}),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } } });
    const page = document as Document & { __sentinelTrack: (id: string) => void };
    for (let index = 0; index < 59; index++) page.__sentinelTrack("pending-" + index);
    await waitFor(() => expect(button("Pause")).toBeDefined());
    button("Pause")?.click();
    button("Measure now")?.click();
    expect(requests).toHaveLength(1);
    expect(requests[0]).toMatchObject({ action: "control_guard", params: { command: "pause" } });
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        "Wait for action progress before requesting more work.",
      ),
    );
  });

  it("retains later-page suggestions between spaced walks", async () => {
    const { ready, load, pages, listeners } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    pages.suggestions = {
      later: {
        items: [
          { id: "later", version: "v1", value: { title: "Later-page metric", status: "open" } },
        ],
        nextCursor: null,
      },
    };
    listeners.suggestions?.({ status: "live", items: [], nextCursor: "later" } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Later-page metric"));
    const oldButton = button("Guard this");
    listeners.suggestions?.({ status: "live", items: [], nextCursor: "later" } as never);
    await waitFor(() => expect(button("Guard this")).not.toBe(oldButton));
    expect(document.body.textContent).toContain("Later-page metric");
  });

  it("defines scheduled monitoring, approved destructive work and copy ownership", () => {
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/sys_space_list lists only the person's own spaces/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/space ID or link/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(
      /Pushing the branch and opening its reviewable PR are allowed/i,
    );
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(
      /Merging, deploying, reverting, quarantining, flag ramps/,
    );
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/Drive the PR through review and CI to merge-ready/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(
      /Measurements under the approved plan.*covered by Go/,
    );
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(
      /changes to shared, staging or production environments require/,
    );
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/measurement_timer_id/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/interval_s and repeat true/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/seconds` 3600, `repeat` true/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/interval is below 120 seconds/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/Pause or Stop cancels only this session's timers/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/do not create a second measurement schedule/);
    expect(REGRESSION_SENTINEL_GUIDE).toMatch(/never message the source loop or cancel its timers/);
    const start = REGRESSION_SENTINEL_REVISION.actions!.find(
      (action) => action.name === "start_guard",
    )!;
    expect(start.params).toMatchObject({ required: ["sentinel_id", "plan_revision"] });
    expect(start.description).toContain("freshly read the sentinel");
    expect(start.description).toContain("stage `planned`");
    expect(start.description).toContain("matching sentinel ID and plan revision");
    expect(start.description).toContain("without creating a loop or timers");
    expect(start.description).toContain(
      "after a conflict re-read and re-check the stage, ID and revision",
    );
    expect(start.description).toContain("Only after the conditional claim succeeds");
  });

  it("binds evaluation and revision to their displayed target and plan", async () => {
    const { ready, load, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { title: "Build time", stage: "new" } } });
    await waitFor(() => expect(button("Evaluate")).toBeDefined());
    button("Evaluate")?.click();
    expect(requests[0].params).toMatchObject({ sentinel_id: "m1" });
    const evaluate = REGRESSION_SENTINEL_REVISION.actions!.find(
      (item) => item.name === "evaluate_metric",
    )!;
    const revise = REGRESSION_SENTINEL_REVISION.actions!.find(
      (item) => item.name === "revise_plan",
    )!;
    expect(evaluate.params).toMatchObject({ required: ["sentinel_id"] });
    expect(evaluate.description).toMatch(/refuse.*params.sentinel_id/i);
    expect(revise.params).toMatchObject({ required: ["sentinel_id", "plan_revision", "feedback"] });
    expect(revise.description).toMatch(
      /refuse if params.sentinel_id or params.plan_revision differs/,
    );
    expect(revise.description).toMatch(/report done/);
    for (const description of [
      evaluate.description,
      revise.description,
      REGRESSION_SENTINEL_GUIDE,
    ]) {
      expect(description).toContain(
        "Before planning work and every write, freshly read the sentinel",
      );
      expect(description).toContain("`new`, `evaluating`, `planned`, or `not_feasible`");
      expect(description).toContain("refuse without changing anything");
      expect(description).toContain("report `done`");
      expect(description).toContain(
        "after any conditional-write conflict re-read and re-check the stage before retrying",
      );
    }
  });

  it.each([
    ["Evaluate", "new"],
    ["Revise plan", "planned"],
  ])(
    "does not send a stale %s after Go even if the revision is unchanged",
    async (label, stage) => {
      const { ready, load, collection, listeners, requests } = startSentinel();
      await waitFor(() => expect(ready()).toBe(true));
      await load({ sentinels: { m1: { ...PLANNED, stage } } });
      await waitFor(() => expect(button(label)).toBeDefined());
      if (label === "Revise plan") typeInto("#feedback", "Revise the plan");
      const stale = button(label)!;
      const running = await collection("sentinels").replace("m1", {
        ...PLANNED,
        stage: "guarding",
      });
      listeners.sentinels?.({ status: "live", items: [running], nextCursor: null } as never);
      await waitFor(() => expect(button("Measure now")).toBeDefined());
      expect((running.value as typeof PLANNED).plan.revision).toBe(1);
      stale.click();
      expect(requests).toHaveLength(0);
    },
  );

  it("leaves a scan retry available without blocking a newly chosen metric", async () => {
    let scanAttempts = 0;
    const { ready, load, requests, listeners } = startSentinel({
      request: (action) =>
        action === "scan_metrics" && ++scanAttempts === 1
          ? Promise.reject(
              Object.assign(new Error("timeout"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "scan-op",
              }),
            )
          : Promise.resolve({ actionId: "accepted" }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Find metrics")).toBeDefined());
    button("Find metrics")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    typeInto("#title", "Build time");
    button("Guard this metric")?.click();
    await waitFor(() => expect(button("Evaluate")).toBeDefined());
    listeners.tasks?.({ status: "live", items: [], nextCursor: null } as never);
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(button("Evaluate")?.disabled).toBe(false);
    expect(button("Pick a different metric")?.disabled).toBe(false);
    button("Retry")?.click();
    await waitFor(() =>
      expect(requests.filter((request) => request.action === "scan_metrics")).toHaveLength(2),
    );
    expect(requests[1].options).toEqual({ idempotencyKey: "scan-op" });
  });

  it.each(["reconnecting", "stale"])(
    "does not treat an initial empty %s snapshot as loaded",
    async (status) => {
      const { ready, listeners } = startSentinel();
      await waitFor(() => expect(ready()).toBe(true));
      for (const name of COLLECTIONS.filter((collectionName) => collectionName !== "sentinels"))
        listeners[name]?.({ status: "live", items: [], nextCursor: null } as never);
      listeners.sentinels?.({ status, items: [], nextCursor: null } as never);
      await waitFor(() => expect(document.body.textContent).toContain("Loading…"));
      expect(button("Guard this metric")).toBeUndefined();
      expect(document.getElementById("conn")?.textContent).toContain(
        status === "stale" ? "Offline" : "Reconnecting",
      );
      listeners.sentinels?.({ status: "live", items: [], nextCursor: null } as never);
      await waitFor(() => expect(button("Guard this metric")).toBeDefined());
    },
  );

  it("keeps a loaded target visible on an empty reconnecting snapshot", async () => {
    const { ready, load, listeners } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    listeners.sentinels?.({ status: "reconnecting", items: [], nextCursor: null } as never);
    await waitFor(() => expect(document.getElementById("conn")?.textContent).toBe("Reconnecting…"));
    expect(button("Go: start guarding")).toBeDefined();
    expect(button("Guard this metric")).toBeUndefined();
  });

  it("dismisses an open suggestion and frees its open slot", async () => {
    const { ready, load, collection } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { s1: { title: "Build time", status: "open" } } });
    await waitFor(() => expect(button("Dismiss")).toBeDefined());
    button("Dismiss")?.click();
    await waitFor(async () =>
      expect((await collection("suggestions").get("s1"))?.value).toMatchObject({
        status: "dismissed",
      }),
    );
    await waitFor(() => expect(button("Dismiss")).toBeUndefined());
  });

  it("shows not-feasible blockers and does not send a revision without a revision number", async () => {
    const { ready, load, collection, listeners, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: {
        m1: {
          ...PLANNED,
          stage: "not_feasible",
          feasibility: {
            verdict: "not_feasible",
            summary: "Benchmark unavailable",
            checks: ["Connect the measurement tool"],
          },
        },
      },
    });
    await waitFor(() => expect(document.body.textContent).toContain("Benchmark unavailable"));
    expect(document.body.textContent).toContain("Connect the measurement tool");
    const changed = await collection("sentinels").replace("m1", {
      ...PLANNED,
      plan: { summary: "Missing revision" },
    });
    listeners.sentinels?.({ status: "live", items: [changed], nextCursor: null } as never);
    await waitFor(() => expect(button("Revise plan")).toBeDefined());
    expect(button("Revise plan")?.disabled).toBe(true);
    expect(button("Go: start guarding")?.disabled).toBe(true);
    expect(requests).toHaveLength(0);
  });

  it("shows Metric as the current step before a target is picked", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Guard this metric")).toBeDefined());
    const steps = [...document.querySelectorAll(".stepper .step")];
    expect(steps).toHaveLength(4);
    expect(steps.map((step) => step.textContent)).toEqual([
      "1 · Metric",
      "2 · Check",
      "3 · Plan",
      "4 · Guarding",
    ]);
    expect(steps[0].getAttribute("aria-current")).toBe("step");
    expect(steps.slice(1).every((step) => !step.hasAttribute("aria-current"))).toBe(true);
  });

  it("sizes a chart to its container and redraws it at a fixed pixel height", async () => {
    let measuredWidth = 1100;
    vi.spyOn(SVGElement.prototype, "getBoundingClientRect").mockImplementation(
      () => ({ width: measuredWidth }) as DOMRect,
    );
    const { ready, load } = startSentinel({ resizeObserver: true });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: { m1: { ...PLANNED, stage: "guarding" } },
      series: {
        s1: { sentinel_id: "m1", name: "Build time", points: [{ value: 60 }, { value: 70 }] },
      },
    });
    await waitFor(() =>
      expect(document.querySelector("svg.chart")?.getAttribute("viewBox")).toBe("0 0 1100 250"),
    );
    const svg = document.querySelector("svg.chart")!;
    expect(svg.getAttribute("height")).toBe("250");
    expect(REGRESSION_SENTINEL_HTML).toContain(
      "svg.chart { display: block; width: 100%; height: 250px;",
    );
    expect(REGRESSION_SENTINEL_HTML).toContain("font-size: 11px;");
    const resizeDocument = document as Document & {
      __chartResize?: () => void;
      __chartObserved?: Element;
    };
    expect(resizeDocument.__chartObserved).toBe(svg);
    measuredWidth = 480;
    resizeDocument.__chartResize?.();
    expect(svg.getAttribute("viewBox")).toBe("0 0 480 250");
    expect(svg.getAttribute("height")).toBe("250");
    expect(svg.innerHTML).not.toMatch(/NaN|Infinity/);
  });

  it("previews synthetic results with all mutating controls disabled", async () => {
    const { requests, writes } = startSentinel({ preview: true });
    await waitFor(() => expect(document.body.textContent).toContain("Build time rose above 66 s"));
    expect(document.body.textContent).toContain("Example data; editing and actions are off.");
    expect(document.body.textContent).toContain("Culprit: Commit c4");
    expect(document.body.textContent).toContain("Waiting on you");
    const mutating = [
      ...document.querySelectorAll<HTMLInputElement | HTMLButtonElement | HTMLTextAreaElement>(
        "[data-omnigent-requires]",
      ),
    ];
    expect(mutating.length).toBeGreaterThan(0);
    expect(mutating.every((item) => item.disabled)).toBe(true);
    expect(button("Table")?.disabled).toBe(false);
    button("Table")?.click();
    await waitFor(() =>
      expect(document.querySelector("table.data")?.textContent).toContain("60 s"),
    );
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
  });

  it("allows the example table without issuing writes or actions", async () => {
    const { ready, load, requests, writes } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("See an example")).toBeDefined());
    button("See an example")?.click();
    await waitFor(() => expect(button("Table")).toBeDefined());
    expect(button("Table")?.disabled).toBe(false);
    button("Table")?.click();
    await waitFor(() =>
      expect(document.querySelector("table.data")?.textContent).toContain("60 s"),
    );
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    button("Leave example")?.click();
    await waitFor(() => expect(button("Guard this metric")).toBeDefined());
  });

  it("recovers an evaluating sentinel by retrying or discarding", async () => {
    const { ready, load, requests, progress } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "evaluating" } } });
    await waitFor(() => expect(button("Retry evaluation")).toBeDefined());
    expect(button("Pick a different metric")?.disabled).toBe(false);
    button("Retry evaluation")?.click();
    expect(requests).toMatchObject([{ action: "evaluate_metric", params: { sentinel_id: "m1" } }]);
    await waitFor(() => expect(button("Pick a different metric")?.disabled).toBe(true));
    await waitFor(() => expect(progress.length).toBeGreaterThan(1));
    progress[0]({
      status: "live",
      items: [
        { id: "a1", action: "evaluate_metric", status: "failed", summary: "Evaluation stopped" },
      ],
    });
    await waitFor(() => expect(button("Pick a different metric")?.disabled).toBe(false));
    button("Pick a different metric")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(button("Guard this metric")).toBeDefined());
    expect(requests).toHaveLength(1);
  });

  it("creates a metric, then requests evaluation on a fresh click", async () => {
    const { ready, load, writes, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Guard this metric")).toBeDefined());
    typeInto("#title", "Build time");
    button("Guard this metric")?.click();
    await waitFor(() => expect(button("Evaluate")).toBeDefined());
    expect(writes).toHaveLength(1);
    expect(requests).toHaveLength(0);
    button("Evaluate")?.click();
    expect(requests).toMatchObject([
      {
        action: "evaluate_metric",
        params: { request_id: expect.stringMatching(/^request-/) },
        writesBefore: 1,
      },
    ]);
  });

  it("retires a lost creation when its exact record is observed", async () => {
    let attempts = 0;
    const { ready, load, requests, writes, listeners, collection } = startSentinel({
      createHook: async (name, value, options, create) => {
        const doc = await create(value, options);
        if (name === "sentinels" && ++attempts === 1)
          throw Object.assign(new Error("lost receipt"), { code: "DEADLINE_EXCEEDED" });
        return doc;
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    await waitFor(() => expect(button("Guard this metric")).toBeDefined());
    typeInto("#title", "Build time");
    button("Guard this metric")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const created = writes[0];
    const doc = await collection("sentinels").get(created.id);
    listeners.sentinels?.({ status: "live", items: [doc], nextCursor: null } as never);
    await waitFor(() => expect(button("Pick a different metric")).toBeDefined());
    expect(button("Retry")).toBeUndefined();
    button("Pick a different metric")?.click();
    await waitFor(() => expect(button("Discard")).toBeDefined());
    button("Discard")?.click();
    await waitFor(() => expect(button("Guard this metric")).toBeDefined());
    typeInto("#title", "Startup latency");
    button("Guard this metric")?.click();
    await waitFor(() => expect(button("Evaluate")).toBeDefined());
    expect(attempts).toBe(2);
    expect(requests).toHaveLength(0);
  });

  it("renders plan Markdown as safe headings and lists", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: {
        m1: {
          ...PLANNED,
          plan: {
            ...PLANNED.plan,
            markdown:
              "### Approach\n- Run the local benchmark\n- Check **noise**\n\n<img src=x onerror=alert(1)>",
          },
        },
      },
    });
    await waitFor(() =>
      expect(document.querySelector("#plan-card .md h4")?.textContent).toBe("Approach"),
    );
    expect(
      [...document.querySelectorAll("#plan-card .md li")].map((item) => item.textContent),
    ).toEqual(["Run the local benchmark", "Check noise"]);
    expect(document.querySelector("#plan-card .md li strong")?.textContent).toBe("noise");
    expect(document.querySelector("#plan-card .md img")).toBeNull();
    expect(document.querySelector("#plan-card .md")?.textContent).toContain(
      "<img src=x onerror=alert(1)>",
    );
  });

  it("retries an uncertain create even if its suggestion was dismissed elsewhere", async () => {
    let attempts = 0;
    const { ready, load, collection, listeners } = startSentinel({
      createHook: (name, value, options, create) => {
        if (name === "sentinels" && ++attempts === 1)
          return Promise.reject(Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED" }));
        return create(value, options);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ suggestions: { s1: { title: "Build time", status: "open" } } });
    await waitFor(() => expect(button("Guard this")).toBeDefined());
    button("Guard this")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const dismissed = await collection("suggestions").replace("s1", {
      title: "Build time",
      status: "dismissed",
    });
    listeners.suggestions?.({ status: "live", items: [dismissed], nextCursor: null } as never);
    await waitFor(() => expect(button("Guard this")).toBeUndefined());
    button("Retry")?.click();
    await waitFor(() => expect(button("Evaluate")).toBeDefined());
    expect(attempts).toBe(2);
  });

  it.each([
    ["planned", "Plan ready", "warn"],
    ["guarding", "Guarding", "good"],
    ["paused", "Paused", "warn"],
    ["not_feasible", "Not workable", "crit"],
  ])("shows a human-readable %s status and progress", async (stage, label, tone) => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage } } });
    await waitFor(() => expect(document.querySelector("main .badge")?.textContent).toBe(label));
    expect(document.querySelector("main .badge")?.classList.contains(tone)).toBe(true);
    expect(document.querySelector("main .badge")?.textContent).not.toBe(stage);
    expect(
      [...document.querySelectorAll(".stepper .step")].map((item) => item.textContent),
    ).toEqual([
      expect.stringContaining("Metric"),
      expect.stringContaining("Check"),
      expect.stringContaining("Plan"),
      expect.stringContaining("Guarding"),
    ]);
  });

  it.each([
    [3600, "every hour"],
    [86400, "every day"],
    [21600, "every 6 hours"],
    [120, "every 2 minutes"],
    [125, "every 125 seconds"],
  ])("describes a %i-second schedule as %s", async (seconds, label) => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: { m1: { ...PLANNED, plan: { ...PLANNED.plan, interval_s: seconds } } },
    });
    await waitFor(() =>
      expect(document.querySelector("#plan-card")?.textContent).toContain("Schedule: " + label),
    );
  });

  it("presents a waiting plan and its decisions in one highlighted card", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(document.querySelector("#plan-card.attn-soft")).not.toBeNull());
    expect(document.querySelector("#plan-waiting .needs-pill")?.textContent).toContain(
      "Plan waiting for your go",
    );
    expect(document.querySelector("#plan-card")?.textContent).toContain("Waiting for your go");
    const go = button("Go: start guarding"),
      revise = button("Revise plan"),
      discard = button("Pick a different metric");
    expect(go?.parentElement).toBe(revise?.parentElement);
    expect(go?.parentElement).toBe(discard?.parentElement);
  });

  it.each([
    ["feasible", "Workable", "good"],
    ["caveats", "Workable, with caveats", "warn"],
    ["not_feasible", "Not workable right now", "crit"],
  ])(
    "shows %s feasibility with explicit check statuses and notes",
    async (verdict, label, tone) => {
      const { ready, load } = startSentinel();
      await waitFor(() => expect(ready()).toBe(true));
      await load({
        sentinels: {
          m1: {
            ...PLANNED,
            feasibility: {
              verdict,
              summary: "Checked the measurement.",
              check_details: [
                { label: "Benchmark runs", status: "pass", note: "Command verified" },
                { label: "Noise", status: "warn", note: "Repeat measurements" },
                { label: "Tool access", status: "fail", note: "Needs access" },
              ],
            },
          },
        },
      });
      await waitFor(() => expect(document.querySelector(".verdict")?.textContent).toContain(label));
      expect(document.querySelector(".verdict")?.classList.contains(tone)).toBe(true);
      const checks = [...document.querySelectorAll(".checks li")];
      expect(checks).toHaveLength(3);
      for (const [index, status, note] of [
        [0, "pass", "Command verified"],
        [1, "warn", "Repeat measurements"],
        [2, "fail", "Needs access"],
      ] as const) {
        expect(checks[index].querySelector(".icon")?.getAttribute("aria-label")).toBe(status);
        expect(checks[index].textContent).toContain(note);
      }
    },
  );

  it("shows legacy checks without inventing a status", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: {
        m1: {
          ...PLANNED,
          feasibility: {
            verdict: "feasible",
            summary: "The baseline is noisy",
            checks: ["Tool checked"],
          },
        },
      },
    });
    await waitFor(() =>
      expect(document.querySelector(".checks li")?.textContent).toContain("Tool checked"),
    );
    expect(document.querySelector(".checks .icon")?.getAttribute("aria-label")).toBe(
      "Status not recorded",
    );
    expect(document.querySelector('[aria-label="Feasibility"]')?.textContent).toContain(
      "The baseline is noisy",
    );
  });

  it("shows running tiles, waiting tasks and a chart data table", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: { m1: { ...PLANNED, stage: "guarding" } },
      tasks: { t1: WAITING },
      series: {
        s1: {
          sentinel_id: "m1",
          name: "Build time",
          unit: "s",
          baseline: 60,
          threshold: 66,
          points: [{ value: 60 }, { value: 70, commit: "abc" }],
        },
      },
    });
    await waitFor(() => expect(document.querySelectorAll(".tile")).toHaveLength(4));
    expect(document.querySelector('[aria-label="Waiting on you"]')).not.toBeNull();
    expect(document.querySelector("svg.chart")).not.toBeNull();
    button("Table")?.click();
    await waitFor(() =>
      expect(document.querySelector("table.data")?.textContent).toContain("70 s"),
    );
    expect(document.querySelector("table.data")?.textContent).toContain("abc");
  });

  it.each([
    ["description", "#description", {}],
    ["feedback", "#feedback", { sentinels: { m1: PLANNED } }],
    [
      "task answer",
      "#resp-t1",
      { sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } },
    ],
  ])(
    "preserves focus, draft and selection through a poll in %s",
    async (_label, selector, records) => {
      const { ready, load, listeners } = startSentinel();
      await waitFor(() => expect(ready()).toBe(true));
      await load(records);
      await waitFor(() => expect(document.querySelector(selector)).not.toBeNull());
      typeInto(selector, "A draft answer");
      const before = document.querySelector(selector) as HTMLTextAreaElement;
      before.focus();
      before.setSelectionRange(2, 7, "backward");
      listeners.series?.({ status: "live", items: [], nextCursor: null } as never);
      await waitFor(() => expect(document.querySelector(selector)).not.toBe(before));
      const after = document.querySelector(selector) as HTMLTextAreaElement;
      expect(document.activeElement).toBe(after);
      expect(after.value).toBe("A draft answer");
      expect([after.selectionStart, after.selectionEnd, after.selectionDirection]).toEqual([
        2,
        7,
        "backward",
      ]);
    },
  );

  it("does not restore answer focus onto a different question", async () => {
    const { ready, load, listeners, collection } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(document.querySelector("#resp-t1")).not.toBeNull());
    const before = document.querySelector("#resp-t1") as HTMLTextAreaElement;
    before.focus();
    const changed = await collection("tasks").replace("t1", {
      ...WAITING,
      ask: "Approve another change?",
      asked_at: "2026-01-01T00:01:00Z",
    });
    listeners.tasks?.({ status: "live", items: [changed], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Approve another change?"));
    expect(document.activeElement).not.toBe(document.querySelector("#resp-t1"));
  });

  it.each([
    ["Go: start guarding", "start_guard", "go"],
    ["Revise plan", "revise_plan", "feedback"],
  ])("shows and retries only a failed feedback save after %s", async (label, action, kind) => {
    const { ready, load, failing, requests, collection, listeners } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    typeInto("#feedback", "Use local runs");
    failing.sentinels = 1;
    button(label)?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Sent, but saving feedback failed"),
    );
    const guarding = await collection("sentinels").replace("m1", { ...PLANNED, stage: "guarding" });
    listeners.sentinels?.({ status: "live", items: [guarding], nextCursor: null } as never);
    await waitFor(() => expect(button("Measure now")).toBeDefined());
    expect(document.body.textContent).toContain("Sent, but saving feedback failed");
    button("Retry")?.click();
    await waitFor(async () =>
      expect((await collection("sentinels").get("m1"))?.value).toMatchObject({
        feedback: [expect.objectContaining({ text: "Use local runs", kind })],
      }),
    );
    expect(requests).toHaveLength(1);
    expect(requests[0].action).toBe(action);
  });

  it.each([
    ["scan_metrics", "Find metrics", "failed", "No metrics available"],
    ["start_guard", "Go: start guarding", "done", "The plan changed; review it first"],
  ])("shows the terminal summary for accepted %s", async (action, label, status, summary) => {
    const { ready, load, progress } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load(action === "scan_metrics" ? {} : { sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button(label)).toBeDefined());
    button(label)?.click();
    await waitFor(() => expect(progress.length).toBeGreaterThan(1));
    progress[0]({
      status: "live",
      items: [{ id: "a1", action, status, summary: summary + " <img src=x onerror=alert(1)>" }],
    });
    await waitFor(() => expect(document.body.textContent).toContain(summary));
    expect(document.querySelector("main img")).toBeNull();
  });

  it.each(["guarding", "done"])(
    "does not send a stale Go after the sentinel becomes %s",
    async (stage) => {
      const { ready, load, collection, listeners, requests } = startSentinel();
      await waitFor(() => expect(ready()).toBe(true));
      await load({ sentinels: { m1: PLANNED } });
      await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
      const stale = button("Go: start guarding")!;
      const changed = await collection("sentinels").replace("m1", { ...PLANNED, stage });
      listeners.sentinels?.({ status: "live", items: [changed], nextCursor: null } as never);
      await waitFor(() =>
        expect(button(stage === "guarding" ? "Measure now" : "Guard again")).toBeDefined(),
      );
      stale.click();
      expect(requests).toHaveLength(0);
    },
  );

  it("explains that revision requires feedback", async () => {
    const { ready, load, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Revise plan")).toBeDefined());
    button("Revise plan")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Add feedback before revising the plan."),
    );
    expect(requests).toHaveLength(0);
    typeInto("#feedback", "Use local runs");
    button("Revise plan")?.click();
    expect(requests).toMatchObject([
      { action: "revise_plan", params: { feedback: "Use local runs" } },
    ]);
  });

  it.each([undefined, "2026-01-01T00:00:00Z"])(
    "fits feedback after updating an absent or second-precision timestamp (%s)",
    async (updatedAt) => {
      const limit = 26 * 1024;
      const { ready, load, collection, writes } = startSentinel({
        replaceHook: (name, id, value, _options, replace) => {
          if (name === "sentinels" && jsonBytes(value) > limit)
            return Promise.reject(new Error("Record exceeds budget"));
          return replace(id, value);
        },
      });
      await waitFor(() => expect(ready()).toBe(true));
      const sentinel = {
        ...PLANNED,
        description: "d".repeat(4000),
        metric: { ...PLANNED.metric, how_measured: "m".repeat(2000) },
        feasibility: { summary: "s".repeat(4000) },
        plan: { ...PLANNED.plan, markdown: "p".repeat(12000) },
        status_note: "n".repeat(2000),
        ...(updatedAt ? { updated_at: updatedAt } : {}),
      };
      await load({ sentinels: { m1: sentinel } });
      await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
      typeInto("#feedback", "f".repeat(3500));
      button("Go: start guarding")?.click();
      await waitFor(() =>
        expect(writes.filter((write) => write.collection === "sentinels")).toHaveLength(1),
      );
      const saved = await collection("sentinels").get("m1");
      expect(jsonBytes(saved?.value)).toBeLessThanOrEqual(limit);
      expect(saved?.value).toMatchObject({
        updated_at: expect.stringMatching(/\.\d{3}Z$/),
        feedback: [expect.objectContaining({ kind: "go", text: expect.any(String) })],
      });
    },
  );

  it("shows the complete measurement plan before Go", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: {
        m1: {
          ...PLANNED,
          metric: { ...PLANNED.metric, how_measured: "Run the local benchmark" },
          plan: {
            ...PLANNED.plan,
            markdown: "Five runs on each revision",
            noise: "Two percent",
            bisect: "Bisect the commits",
            fix: "Open a fix PR",
          },
        },
      },
    });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    for (const text of [
      "Five runs on each revision",
      "Run the local benchmark",
      "every hour",
      "Two percent",
      "Bisect the commits",
      "Open a fix PR",
      "Threshold66 s",
    ])
      expect(document.body.textContent).toContain(text);
  });

  it("requests Go before writing feedback and retries an uncertain receipt with the same IDs", async () => {
    let count = 0;
    const { ready, load, writes, requests } = startSentinel({
      request: () => {
        count++;
        return count === 1
          ? Promise.reject(
              Object.assign(new Error("timeout"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "op1",
              }),
            )
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    typeInto("#feedback", "Use the local benchmark");
    button("Go: start guarding")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(writes).toHaveLength(0);
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(requests).toHaveLength(2);
    expect(requests[0].params).toMatchObject({
      sentinel_id: "m1",
      plan_revision: 1,
      note: "Use the local benchmark",
    });
    expect(requests[1].params).toEqual(requests[0].params);
    expect(requests[1].options).toEqual({ idempotencyKey: "op1" });
    expect(requests[0].writesBefore).toBe(0);
  });

  it("allows a definite click refusal to retry and save its continuation", async () => {
    let count = 0;
    const { ready, load, writes, requests } = startSentinel({
      request: () => {
        count++;
        return count === 1
          ? Promise.reject(
              Object.assign(new Error("Only right after a click"), {
                code: "PERMISSION_DENIED",
                operationId: "gate-op",
              }),
            )
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    typeInto("#feedback", "Use local runs");
    button("Go: start guarding")?.click();
    await waitFor(() => expect(button("Retry")?.disabled).toBe(false));
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(requests[1].params).toEqual(requests[0].params);
  });

  it("does not retry a lost pre-start receipt against a changed plan", async () => {
    const { ready, load, requests, collection, listeners } = startSentinel({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "op1" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    button("Go: start guarding")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const changed = await collection("sentinels").replace("m1", {
      ...PLANNED,
      plan: { ...PLANNED.plan, revision: 2 },
    });
    listeners.sentinels?.({ status: "live", items: [changed], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("different target or plan"));
    expect(button("Retry")).toBeUndefined();
    expect(requests).toHaveLength(1);
  });

  it("does not save stale feedback when a Go receipt arrives after the plan changes", async () => {
    let resolve!: (value: { actionId: string }) => void;
    const { ready, load, writes, collection, listeners } = startSentinel({
      request: () =>
        new Promise((done) => {
          resolve = done;
        }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    typeInto("#feedback", "Use local runs");
    button("Go: start guarding")?.click();
    const changed = await collection("sentinels").replace("m1", {
      ...PLANNED,
      plan: { ...PLANNED.plan, revision: 2 },
    });
    writes.splice(0);
    listeners.sentinels?.({ status: "live", items: [changed], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Plan · revision 2"));
    resolve({ actionId: "a1" });
    await new Promise((done) => {
      setTimeout(done, 30);
    });
    expect(writes).toHaveLength(0);
  });

  it("reconciles a lost pre-start receipt only from matching terminal progress", async () => {
    const { ready, load, writes, requests, progress, collection, listeners } = startSentinel({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), { code: "DEADLINE_EXCEEDED", operationId: "op1" }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED } });
    await waitFor(() => expect(button("Revise plan")).toBeDefined());
    typeInto("#feedback", "Use local runs");
    button("Revise plan")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const changed = await collection("sentinels").replace("m1", {
      ...PLANNED,
      plan: { ...PLANNED.plan, revision: 2 },
    });
    writes.splice(0);
    listeners.sentinels?.({ status: "live", items: [changed], nextCursor: null } as never);
    const params = requests[0].params as Record<string, unknown>;
    expect(params).toMatchObject({
      sentinel_id: "m1",
      plan_revision: 1,
      feedback: "Use local runs",
    });
    progress[0]({
      status: "live",
      items: [
        {
          id: "wrong",
          action: "revise_plan",
          params: { ...params, request_id: "wrong" },
          status: "done",
        },
      ],
    });
    await waitFor(() => expect(button("Go: start guarding")?.disabled).toBe(true));
    progress[0]({
      status: "live",
      items: [{ id: "right", action: "revise_plan", params, status: "done" }],
    });
    await waitFor(() => expect(button("Go: start guarding")?.disabled).toBe(false));
    expect(document.body.textContent).toContain("Review the current plan");
    expect(writes).toHaveLength(0);
  });

  it("keeps an already-recorded first answer", async () => {
    let resolve!: (value: { actionId: string }) => void;
    const { ready, load, writes, collection } = startSentinel({
      request: () =>
        new Promise((done) => {
          resolve = done;
        }),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await collection("tasks").replace("t1", {
      ...WAITING,
      response: { decision: "reject", text: "No", answer_id: "first" },
    });
    writes.splice(0);
    resolve({ actionId: "a1" });
    await waitFor(() =>
      expect(document.body.textContent).toContain("Someone already answered this"),
    );
    expect(writes).toHaveLength(0);
    expect((await collection("tasks").get("t1"))?.value).toMatchObject({
      response: { answer_id: "first" },
    });
  });

  it("keeps a competing answer written between read and replace", async () => {
    let competing = true;
    const { ready, load, requests, collection } = startSentinel({
      replaceHook: async (name, id, value, options, replace) => {
        if (name === "tasks" && competing) {
          expect(options).toEqual({ ifVersion: "v1" });
          competing = false;
          await replace(id, {
            ...WAITING,
            response: { decision: "reject", text: "Already decided", answer_id: "first" },
          });
          throw Object.assign(new Error("conflict"), { code: "CONFLICT" });
        }
        return replace(id, value);
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() =>
      expect(document.body.textContent).toContain("Someone already answered this"),
    );
    expect((await collection("tasks").get("t1"))?.value).toMatchObject({
      response: { answer_id: "first", decision: "reject", text: "Already decided" },
    });
    expect(requests).toHaveLength(1);
  });

  it("sends a question-bound first answer before writing it", async () => {
    const { ready, load, writes, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    typeInto("#resp-t1", "Looks good");
    button("Approve")?.click();
    expect(requests).toHaveLength(1);
    const params = requests[0].params as { answer_id: string; question: string; asked_at: string };
    const fingerprint = JSON.stringify([
      WAITING.status,
      WAITING.title,
      WAITING.kind,
      WAITING.ask,
      "",
      [],
      WAITING.asked_at,
    ]);
    expect(params.question).toBe(createHash("sha256").update(fingerprint).digest("hex"));
    expect(params.asked_at).toBe(WAITING.asked_at);
    expect(requests[0].writesBefore).toBe(0);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toMatchObject({
      collection: "tasks",
      value: { response: { answer_id: params.answer_id, text: "Looks good" } },
    });
  });

  it("does not carry an unsent draft into a changed question", async () => {
    const { ready, load, collection, listeners, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    typeInto("#resp-t1", "A note for the old question");
    const changed = await collection("tasks").replace("t1", {
      ...WAITING,
      ask: "Approve a different fix?",
      asked_at: "2026-01-01T00:01:00Z",
    });
    listeners.tasks?.({ status: "live", items: [changed], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Approve a different fix?"));
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).value).toBe("");
    expect(requests).toHaveLength(0);
  });

  it("reuses a timed-out answer's operation and answer IDs on Retry", async () => {
    let count = 0;
    const { ready, load, requests, writes } = startSentinel({
      request: () => {
        count++;
        return count === 1
          ? Promise.reject(
              Object.assign(new Error("timeout"), {
                code: "DEADLINE_EXCEEDED",
                operationId: "answer-op",
              }),
            )
          : Promise.resolve({ actionId: "a1" });
      },
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    expect(button("Approve")?.disabled).toBe(true);
    button("Retry")?.click();
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(requests[1].params).toEqual(requests[0].params);
    expect(requests[1].options).toEqual({ idempotencyKey: "answer-op" });
  });

  it("keeps a new question answerable after an old answer times out", async () => {
    const { ready, load, collection, listeners, requests } = startSentinel({
      request: () =>
        Promise.reject(
          Object.assign(new Error("timeout"), {
            code: "DEADLINE_EXCEEDED",
            operationId: "old-answer",
          }),
        ),
    });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    button("Approve")?.click();
    await waitFor(() => expect(button("Retry")).toBeDefined());
    const changed = await collection("tasks").replace("t1", {
      ...WAITING,
      ask: "Approve a different fix?",
      asked_at: "2026-01-01T00:01:00Z",
    });
    listeners.tasks?.({ status: "live", items: [changed], nextCursor: null } as never);
    await waitFor(() => expect(document.body.textContent).toContain("Approve a different fix?"));
    expect(button("Retry")).toBeUndefined();
    expect(button("Approve")?.disabled).toBe(false);
    button("Approve")?.click();
    expect(requests).toHaveLength(2);
    expect(requests[1].params).not.toEqual(requests[0].params);
  });

  it("disables write and action controls for a read-only viewer", async () => {
    const { ready, load, requests, writes } = startSentinel({ can: () => false });
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: PLANNED }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    expect(button("Go: start guarding")?.disabled).toBe(true);
    expect(button("Pick a different metric")?.disabled).toBe(true);
    expect(button("Approve")?.disabled).toBe(true);
    button("Go: start guarding")?.click();
    button("Approve")?.click();
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
  });

  it.each([
    ["Measure now", "guarding", "measure_now", {}, false],
    ["Guard again", "done", "control_guard", { command: "resume" }, false],
    ["Pause", "guarding", "control_guard", { command: "pause" }, false],
    ["Resume", "paused", "control_guard", { command: "resume" }, false],
    ["Stop", "guarding", "control_guard", { command: "stop" }, true],
  ])("wires %s to its action", async (label, stage, action, params, confirm) => {
    const { ready, load, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage } } });
    await waitFor(() => expect(button(label)).toBeDefined());
    button(label)?.click();
    if (confirm) {
      expect(requests).toHaveLength(0);
      await waitFor(() =>
        expect(document.body.textContent).toContain("Stop guarding this metric?"),
      );
      expect(requests).toHaveLength(0);
      button("Stop")?.click();
    }
    expect(
      requests.map(({ action: name, params: sent }) => ({ action: name, params: sent })),
    ).toEqual([{ action, params }]);
    await waitFor(() =>
      expect(document.body.textContent).toContain(
        action === "measure_now" ? "Measure now (pending)" : "Update guard (pending)",
      ),
    );
    expect(requests).toHaveLength(1);
  });

  it("shows a copied sentinel's resume control and blocks Stop while Pause is pending", async () => {
    const { ready, load } = startSentinel({ request: () => new Promise(() => {}) });
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: { m1: { ...PLANNED, stage: "guarding", owner_space_id: "source-space" } },
    });
    await waitFor(() => expect(button("Resume")).toBeDefined());
    expect(document.body.textContent).toContain("Copied from another space");
    button("Stop")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("Stop guarding this metric?"));
    button("Pause")?.click();
    await waitFor(() => expect(button("Stop")?.disabled).toBe(true));
  });

  it("follows an empty first sentinel page before offering metric creation", async () => {
    const { ready, load, pages, listeners } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load();
    pages.sentinels = {
      later: { items: [{ id: "m1", version: "v1", value: PLANNED }], nextCursor: null },
    };
    listeners.sentinels?.({ status: "live", items: [], nextCursor: "later" } as never);
    await waitFor(() => expect(button("Go: start guarding")).toBeDefined());
    expect(button("Guard this metric")).toBeUndefined();
  });

  it("preserves an oversized multibyte answer without requesting or writing", async () => {
    const { ready, load, writes, requests } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({ sentinels: { m1: { ...PLANNED, stage: "guarding" } }, tasks: { t1: WAITING } });
    await waitFor(() => expect(button("Approve")).toBeDefined());
    const text = "🙂".repeat(2100);
    typeInto("#resp-t1", text);
    button("Approve")?.click();
    await waitFor(() => expect(document.body.textContent).toContain("This is too long to send"));
    expect(requests).toHaveLength(0);
    expect(writes).toHaveLength(0);
    expect((document.querySelector("#resp-t1") as HTMLTextAreaElement).value).toBe(text);
  });

  it("draws a constant measurement series with reference lines", async () => {
    const value = 60;
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: { m1: { ...PLANNED, stage: "guarding" } },
      series: {
        s1: {
          sentinel_id: "m1",
          name: "Build time",
          baseline: 60,
          threshold: 60,
          points: [{ value: 60 }, { value }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("svg.chart")).not.toBeNull());
    const chart = document.querySelector("svg.chart") as SVGElement;
    expect(chart.innerHTML).not.toMatch(/NaN|Infinity/);
    expect(chart.querySelectorAll("line.grid").length).toBeGreaterThan(0);
    expect(chart.querySelectorAll("line.grid").length).toBeLessThanOrEqual(6);
    expect(chart.textContent).toContain("Baseline");
    expect(chart.textContent).toContain("Threshold");
  });
  it("draws a single measurement point and finite extreme values", async () => {
    const { ready, load } = startSentinel();
    await waitFor(() => expect(ready()).toBe(true));
    await load({
      sentinels: { m1: { ...PLANNED, stage: "guarding" } },
      series: {
        s1: {
          sentinel_id: "m1",
          name: "Build time",
          baseline: 1e300,
          threshold: 1.1e300,
          points: [{ value: 1e300 }],
        },
      },
    });
    await waitFor(() => expect(document.querySelector("svg.chart circle")).not.toBeNull());
    expect(document.querySelector("svg.chart")?.innerHTML).not.toMatch(/NaN|Infinity/);
  });
});
