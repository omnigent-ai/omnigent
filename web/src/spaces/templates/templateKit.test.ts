import { createHash } from "node:crypto";

import { afterEach, describe, expect, it, vi } from "vitest";

import { HILL_CLIMBER_GUIDE } from "./hillClimberTemplate";
import {
  checkingForStallsGuide,
  SPACE_CHART_HELPERS,
  SPACE_INTERACTION_HELPERS,
  SPACE_KIT_HELPERS,
  SPACE_BINDING_HELPERS,
  SPACE_TASK_HELPERS,
  waitingOnPersonGuide,
  workingInParallelGuide,
} from "./templateKit";
import { WHERE_WAS_I_HTML } from "./whereWasITemplate";

const plain = new Function(`${SPACE_KIT_HELPERS}; return plain;`)() as (value: unknown) => string;

describe("plain", () => {
  it("drops Markdown marks from text a session wrote", () => {
    expect(plain("Choose **approve** or `request changes`")).toBe(
      "Choose approve or request changes",
    );
    expect(plain("an _emphasis_ and __strong__ word")).toBe("an emphasis and strong word");
    expect(plain("see [the PR](https://example.com/1)")).toBe("see the PR");
  });

  it("keeps the underscores in snake_case names", () => {
    expect(plain("Ramp smart_reminders_enabled to 10%")).toBe(
      "Ramp smart_reminders_enabled to 10%",
    );
    expect(plain("`dark_mode_v2_enabled` and __init__")).toBe("dark_mode_v2_enabled and init");
  });
});

interface Doc {
  id: string;
  version: string;
  value: unknown;
}
interface Page {
  items: Doc[];
  nextCursor: string | null;
}
interface Snapshot {
  status: string;
  items: Doc[];
  nextCursor: string | null;
}

const kit = new Function(`${SPACE_KIT_HELPERS}; return { watchEveryPage, MAX_EXTRA_PAGES };`)() as {
  watchEveryPage: (
    collection: unknown,
    handler: (items: Doc[], complete: boolean) => void,
    options: { limit: number; intervalMs?: number; walkEveryMs?: number; walkDelayMs?: number },
  ) => unknown;
  MAX_EXTRA_PAGES: number;
};

/** A collection whose records sit one per page, `count` pages in all, and a watch to poll. */
function pagedCollection(count: number) {
  const doc = (n: number): Doc => ({ id: `r${n}`, version: "v1", value: { n } });
  const cursor = (n: number) => (n < count ? `c${n}` : null);
  let watcher: ((snapshot: Snapshot) => void) | null = null;
  const reads: (string | undefined)[] = [];
  const collection = {
    watch(listener: (snapshot: Snapshot) => void) {
      watcher = listener;
      return () => {};
    },
    list({ cursor: from }: { cursor?: string }): Promise<Page> {
      reads.push(from);
      const n = Number(String(from).slice(1));
      return Promise.resolve({ items: [doc(n)], nextCursor: cursor(n + 1) });
    },
  };
  const poll = () => watcher!({ status: "ready", items: [doc(0)], nextCursor: cursor(1) });
  return { collection, poll, reads };
}

const settle = () =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });

describe("watchEveryPage", () => {
  it("walks a long collection over several polls instead of starting again each time", async () => {
    // Eleven pages: more than one poll may read, so the second poll goes on from the first's end.
    const { collection, poll, reads } = pagedCollection(11);
    const calls: { ids: string[]; complete: boolean }[] = [];
    kit.watchEveryPage(
      collection,
      (items, complete) => calls.push({ ids: items.map((item) => item.id), complete }),
      { limit: 1 },
    );

    poll();
    await settle();
    expect(reads).toHaveLength(kit.MAX_EXTRA_PAGES);
    expect(calls.at(-1)).toEqual({
      ids: Array.from({ length: kit.MAX_EXTRA_PAGES + 1 }, (_, n) => `r${n}`),
      complete: false,
    });

    poll();
    await settle();
    // The second poll read only what was left, and the walk is complete.
    expect(reads.slice(kit.MAX_EXTRA_PAGES)).toEqual(["c10"]);
    expect(calls.at(-1)).toEqual({
      ids: Array.from({ length: 11 }, (_, n) => `r${n}`),
      complete: true,
    });

    // A finished walk starts again from the first page on the next poll.
    poll();
    await settle();
    expect(reads[kit.MAX_EXTRA_PAGES + 1]).toBe("c1");
  });

  it("finishes a walk slower than the poll, and delivers it with the newest first page", async () => {
    // Each page answers only when the test lets it, so polls arrive while the walk is reading.
    const { collection, poll, reads } = pagedCollection(3);
    const held: (() => void)[] = [];
    const list = collection.list.bind(collection);
    collection.list = (args: { cursor?: string }) =>
      new Promise<Page>((resolve) => {
        held.push(() => resolve(list(args)));
      });
    const calls: { ids: string[]; complete: boolean }[] = [];
    kit.watchEveryPage(
      collection,
      (items, complete) => calls.push({ ids: items.map((item) => item.id), complete }),
      { limit: 1 },
    );

    poll();
    await settle();
    expect(held).toHaveLength(1);
    // Newer snapshots during the walk neither restart it nor are lost.
    poll();
    poll();
    held.shift()!();
    await settle();
    poll();
    poll();
    held.shift()!();
    await settle();

    expect(reads).toEqual(["c1", "c2"]);
    expect(calls).toEqual([{ ids: ["r0", "r1", "r2"], complete: true }]);
  });
});

describe("keyed", () => {
  const helpers = new Function(`${SPACE_KIT_HELPERS}; return { keyed, el };`)() as {
    keyed: (
      parent: HTMLElement,
      items: string[],
      keyOf: (item: string) => string,
      build: (item: string) => HTMLElement,
    ) => HTMLElement[];
    el: (tag: string, props?: Record<string, unknown>) => HTMLElement;
  };

  it("fades a row in once, not again when its parent is rebuilt on the next draw", () => {
    const fades: string[] = [];
    const original = Element.prototype.animate;
    Element.prototype.animate = function (this: Element, frames: Keyframe[]) {
      if (frames[0] && "opacity" in frames[0]) fades.push(this.getAttribute("data-key") ?? "");
      return {} as Animation;
    } as typeof Element.prototype.animate;
    try {
      const draw = () => {
        // A design that builds its lanes afresh on every draw, then its rows inside them.
        const lane = helpers.el("div");
        helpers.keyed(
          lane,
          ["row-a", "row-b"],
          (item) => item,
          (item) => helpers.el("p", { text: item }),
        );
      };
      draw();
      expect(fades).toEqual(["row-a", "row-b"]);
      draw();
      draw();
      // Drawn moments ago: still the same rows, so they stay visible instead of fading again.
      expect(fades).toEqual(["row-a", "row-b"]);
    } finally {
      Element.prototype.animate = original;
    }
  });
});

describe("watchEveryPage polling budget", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  /** A polled collection of `count` records, 100 a page, counting every bridge request. */
  function polledCollection(count: number, intervalMs: number, requests: { n: number }) {
    const page = (from: number): Page => ({
      items: Array.from({ length: Math.min(100, count - from) }, (_, n) => ({
        id: `r${from + n}`,
        version: "v1",
        value: {},
      })),
      nextCursor: from + 100 < count ? `c${from + 100}` : null,
    });
    return {
      watch(listener: (snapshot: Snapshot) => void) {
        const poll = () => {
          requests.n += 1;
          listener({ status: "ready", ...page(0) });
        };
        poll();
        setInterval(poll, intervalMs);
        return () => {};
      },
      list({ cursor }: { cursor?: string }): Promise<Page> {
        requests.n += 1;
        return Promise.resolve(page(Number(String(cursor).slice(1))));
      },
    };
  }

  it("keeps the template's long histories well inside the request budget", async () => {
    vi.useFakeTimers();
    // As the "Where was I?" template polls its run and dismissal histories.
    expect(WHERE_WAS_I_HTML).toContain("walkEveryMs: RADAR_WALK_EVERY_MS });");
    expect(WHERE_WAS_I_HTML).toContain("walkDelayMs: RADAR_WALK_EVERY_MS / 2 });");
    const requests = { n: 0 };
    kit.watchEveryPage(polledCollection(950, 4000, requests), () => {}, {
      intervalMs: 4000,
      limit: 100,
      walkEveryMs: 60_000,
    });
    kit.watchEveryPage(polledCollection(950, 8000, requests), () => {}, {
      intervalMs: 8000,
      limit: 100,
      walkEveryMs: 60_000,
      walkDelayMs: 30_000,
    });
    const minutes = 5;
    for (let second = 0; second < minutes * 60; second += 1) {
      // oxlint-disable-next-line no-await-in-loop -- each tick lets the pages resolve.
      await vi.advanceTimersByTimeAsync(1000);
    }
    // About 41 a minute, against 240 the bridge allows (and about 225 without spacing):
    // the other watches and the viewer's actions keep most of the budget.
    expect(requests.n / minutes).toBeLessThan(60);
  });
});

interface ActionRow {
  id: string;
  action: string;
  status: string;
  summary?: string | null;
  requestedAt?: string | null;
  params?: Record<string, unknown> | null;
}
interface ActionFailure {
  message: string;
  retry: (() => Promise<unknown>) | null;
  gate: boolean;
}
interface ActionTools {
  act: (
    key: string,
    name: string,
    params: object,
    idempotencyKey?: string,
    onAccepted?: () => Promise<void>,
    retrying?: boolean,
    question?: string,
    binding?: unknown,
  ) => Promise<unknown>;
  track: (id: string) => void;
  mergeActions: (items: ActionRow[]) => void;
  openAction: (name: string) => ActionRow | null;
  lastTracked: (...names: string[]) => ActionRow | null;
  latestAction: (names: string[], belongs?: (action: ActionRow) => boolean) => ActionRow | null;
  reconcileUnresolved: (items: unknown[]) => boolean;
}
interface FreshDoc extends Doc {
  updatedAt: string;
}

const interactionKit = new Function(
  `${SPACE_KIT_HELPERS}\n${SPACE_INTERACTION_HELPERS}\nreturn { createActionTools, confirmInline, markFresh, mergeSnapshot, mergeKnown, jsonBytes, fitTextList, createOnce, RECORD_BUDGET, SPACE_ACTION_PARAMS_BUDGET, actionPayloadOver, retireObservedCreate, settlePendingCreate };`,
)() as {
  RECORD_BUDGET: number;
  SPACE_ACTION_PARAMS_BUDGET: number;
  actionPayloadOver: (
    params: object,
    field?: [string, number],
    budget?: number,
  ) => { count: number; unit: string } | null;
  retireObservedCreate: (
    pending: { id: string; observed?: boolean } | undefined,
    id: string,
  ) => boolean;
  settlePendingCreate: (
    pending: Record<string, { id: string; observed?: boolean; uncertain?: boolean }>,
    key: string,
    create: (entry: { id: string }) => Promise<unknown>,
    describe: (error: unknown) => string,
  ) => Promise<unknown>;
  createOnce: <T, D>(
    pending: Map<string, { value: T; id: string }>,
    key: string,
    buildValue: () => T,
    makeId: () => string,
    create: (value: T, options: { idempotencyKey: string }) => Promise<D>,
  ) => Promise<{ doc: D; value: T } | null>;
  createActionTools: (options: unknown) => ActionTools;
  confirmInline: (
    h: typeof node,
    clear: () => void,
    render: () => void,
    prompt: string,
    label: string,
    yes: () => void,
    disabled: boolean,
  ) => HTMLElement;
  markFresh: (
    fresh: Map<string, { doc: FreshDoc | null; until: number }>,
    name: string,
    id: string,
    doc: FreshDoc | null,
    now: number,
  ) => void;
  mergeSnapshot: (
    merge: unknown,
    known: Map<string, FreshDoc>,
    items: FreshDoc[],
    complete: boolean,
    fresh: Map<string, { doc: FreshDoc | null; until: number }>,
    name: string,
    now: number,
  ) => Map<string, FreshDoc>;
  mergeKnown: unknown;
  jsonBytes: (value: unknown) => number;
  fitTextList: (
    value: { notes?: { text: string }[]; padding?: string },
    field: string,
    entry: { text: string },
    maxItems: number,
    maxBytes: number,
    message: string,
  ) => void;
};

function actionHarness(
  request: (...args: unknown[]) => Promise<{ actionId: string }>,
  config: {
    retryBlockedReason?: (key: string) => string;
    scheduleRender?: () => void;
    isProtected?: (key: string) => boolean;
    isKeyProtected?: (key: string, name: string) => boolean;
  } = {},
) {
  const actions = new Map<string, ActionRow>();
  const tracked: string[] = [];
  const recent: string[] = [];
  const busy = new Set<string>();
  const unresolved = new Map<string, string | null>();
  const unresolvedByKey = new Map<string, string | null>();
  const errs = new Map<string, ActionFailure>();
  const watches: { actionIds?: string[]; intervalMs: number }[] = [];
  const tools = interactionKit.createActionTools({
    client: {
      agent: {
        request,
        watch: (_listener: unknown, options: { actionIds?: string[]; intervalMs: number }) => {
          watches.push(options);
          return { dispose: () => {} };
        },
      },
    },
    actions,
    tracked,
    recent,
    busy,
    unresolved,
    unresolvedByKey,
    isKeyProtected: config.isKeyProtected ?? ((_key: string, name: string) => name === "answer"),
    retryUnknownMessage: "Retry before discarding the target.",
    retryKeyUnknownMessage: "Retry before answering this task again.",
    errs,
    scheduleRender: config.scheduleRender || (() => {}),
    retryBlockedReason: config.retryBlockedReason,
    isDisabled: () => false,
    isProtected: config.isProtected ?? ((key: string) => ["start", "other"].includes(key)),
    blockedKey: "discard",
    openStatuses: ["pending", "queued", "running", "needs_input"],
  });
  return { tools, actions, tracked, recent, busy, unresolved, unresolvedByKey, errs, watches };
}

// Minimal DOM renderer, matching the page's null, boolean, event and child handling.
function node(
  tag: string,
  props: Record<string, unknown> = {},
  ...children: unknown[]
): HTMLElement {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on") && typeof value === "function")
      el.addEventListener(key.slice(2), value as EventListener);
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  const append = (child: unknown): void => {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) child.forEach(append);
    else el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  };
  children.forEach(append);
  return el;
}

describe("interaction helpers", () => {
  it("keeps the opt-in script sources safe to embed", () => {
    for (const source of [
      SPACE_INTERACTION_HELPERS,
      SPACE_TASK_HELPERS,
      SPACE_BINDING_HELPERS,
      SPACE_CHART_HELPERS,
    ]) {
      expect(source).not.toContain("`");
      expect(source).not.toContain("${");
      expect(source).not.toContain("\\");
    }
  });

  it("retries a failed request with its accepted continuation", async () => {
    const request = vi
      .fn()
      .mockRejectedValueOnce({ code: "UNAVAILABLE", operationId: "operation-1" })
      .mockResolvedValueOnce({ actionId: "a1" });
    const { tools, errs, unresolved } = actionHarness(request);
    const accepted = vi.fn().mockResolvedValue(undefined);
    await tools.act("start", "run", {}, undefined, accepted);
    expect(unresolved.get("start")).toBe("operation-1");
    expect(errs.get("start")?.message).toContain("before discarding the target");
    await tools.act("start", "run", {}, "another");
    expect(request).toHaveBeenCalledTimes(1);
    await errs.get("start")!.retry!();
    expect(request).toHaveBeenLastCalledWith(
      "run",
      expect.objectContaining({ request_id: expect.any(String) }),
      { idempotencyKey: "operation-1" },
    );
    expect(request.mock.calls[1][1]).toEqual(request.mock.calls[0][1]);
    expect(accepted).toHaveBeenCalledOnce();
    expect(unresolved.size).toBe(0);
  });

  it.each(["TIMEOUT", "UNAVAILABLE"])(
    "interlocks an unknown %s outcome until the original operation resolves",
    async (code) => {
      const request = vi
        .fn()
        .mockRejectedValueOnce({ code, operationId: "same-key" })
        .mockResolvedValue({ actionId: "accepted" });
      const { tools, unresolved, errs } = actionHarness(request);
      await tools.act("start", "run", {});
      expect(unresolved.get("start")).toBe("same-key");
      await tools.act("start", "run", {}, "different-key");
      await tools.act("other", "run", {}, "different-key");
      expect(request).toHaveBeenCalledTimes(1);
      await errs.get("start")!.retry!();
      expect(request.mock.calls[1][2]).toEqual({ idempotencyKey: "same-key" });
      expect(unresolved.size).toBe(0);
    },
  );

  it("keeps the interlock without offering an unsafe retry when the operation key is missing", async () => {
    const request = vi.fn().mockRejectedValue({ code: "TIMEOUT" });
    const { tools, errs, unresolved } = actionHarness(request);
    await tools.act("start", "run", {});
    expect(unresolved.has("start")).toBe(true);
    expect(errs.get("start")?.retry).toBeNull();
    await tools.act("other", "run", {});
    expect(request).toHaveBeenCalledTimes(1);
  });

  it.each([
    { code: "PERMISSION_DENIED", message: "Action requires a click" },
    { code: "INVALID_ARGUMENT", message: "Bad input" },
  ])("releases the interlock on definite refusal $code", async (error) => {
    const request = vi.fn().mockRejectedValueOnce(error).mockResolvedValue({ actionId: "ok" });
    const { tools, unresolved, errs } = actionHarness(request);
    await tools.act("start", "run", {});
    expect(unresolved.size).toBe(0);
    expect(errs.get("start")?.gate).toBe(error.code === "PERMISSION_DENIED");
    if (error.code === "PERMISSION_DENIED")
      expect(errs.get("start")?.message).toContain("fresh click");
    await tools.act("start", "run", {});
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("interlocks only the uncertain answer key until a retry resolves its stored operation", async () => {
    const request = vi
      .fn()
      .mockRejectedValueOnce({ code: "UNAVAILABLE", operationId: "answer-op" })
      .mockResolvedValueOnce({ actionId: "b" })
      .mockResolvedValueOnce({ actionId: "start" })
      .mockResolvedValueOnce({ actionId: "a" });
    const { tools, errs, unresolved, unresolvedByKey } = actionHarness(request);
    const accepted = vi.fn().mockResolvedValue(undefined);
    await tools.act("answer:a", "answer", { decision: "approve" }, undefined, accepted);
    expect(unresolvedByKey.get("answer:a")).toBe("answer-op");
    expect(errs.get("answer:a")?.message).toContain("before answering this task again");
    expect(unresolved.size).toBe(0);
    await tools.act("answer:a", "answer", { decision: "reject" });
    expect(request).toHaveBeenCalledTimes(1);
    await tools.act("answer:b", "answer", { decision: "approve" });
    await tools.act("start", "run", {});
    expect(request).toHaveBeenCalledTimes(3);
    await errs.get("answer:a")!.retry!();
    expect(request).toHaveBeenLastCalledWith(
      "answer",
      { decision: "approve" },
      { idempotencyKey: "answer-op" },
    );
    expect(accepted).toHaveBeenCalledOnce();
    expect(unresolvedByKey.has("answer:a")).toBe(false);
  });

  it("keeps an unknown answer locked when it has no operation ID", async () => {
    const request = vi.fn().mockRejectedValue({ code: "UNAVAILABLE" });
    const { tools, errs, unresolvedByKey } = actionHarness(request);
    await tools.act("answer:a", "answer", {});
    expect(unresolvedByKey.has("answer:a")).toBe(true);
    expect(errs.get("answer:a")?.retry).toBeNull();
    await tools.act("answer:a", "answer", {});
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("keeps a previously uncertain answer locked if its retry is refused", async () => {
    const request = vi
      .fn()
      .mockRejectedValueOnce({ code: "UNAVAILABLE", operationId: "answer-op" })
      .mockRejectedValueOnce({ code: "PERMISSION_DENIED", message: "Action requires a click" });
    const { tools, errs, unresolvedByKey } = actionHarness(request);
    await tools.act("answer:a", "answer", {});
    await errs.get("answer:a")!.retry!();
    expect(unresolvedByKey.get("answer:a")).toBe("answer-op");
    expect(errs.get("answer:a")?.message).toContain("before answering this task again");
    await tools.act("answer:a", "answer", {});
    expect(request).toHaveBeenCalledTimes(2);
  });

  it.each([
    { code: "PERMISSION_DENIED", message: "Action requires a click" },
    { code: "INVALID_ARGUMENT", message: "Bad input" },
  ])("does not interlock an answer after definite refusal $code", async (error) => {
    const request = vi.fn().mockRejectedValueOnce(error).mockResolvedValue({ actionId: "ok" });
    const { tools, errs, unresolvedByKey } = actionHarness(request);
    await tools.act("answer:a", "answer", {});
    expect(unresolvedByKey.has("answer:a")).toBe(false);
    expect(errs.get("answer:a")?.gate).toBe(error.code === "PERMISSION_DENIED");
    await tools.act("answer:a", "answer", {});
    expect(request).toHaveBeenCalledTimes(2);
  });

  it("blocks a protected retry without sending until its guard clears", async () => {
    const request = vi
      .fn()
      .mockRejectedValueOnce({ code: "UNAVAILABLE", operationId: "start-op" })
      .mockResolvedValue({ actionId: "ok" });
    const render = vi.fn();
    let blocked = true;
    const guard = vi.fn(() => (blocked ? "Work is no longer ready" : ""));
    const { tools, errs, unresolved, busy } = actionHarness(request, {
      retryBlockedReason: guard,
      scheduleRender: render,
    });
    await tools.act("start", "run", {});
    const failure = errs.get("start")!;
    const rendersBefore = render.mock.calls.length;
    await failure.retry!();
    expect(request).toHaveBeenCalledTimes(1);
    expect(guard).toHaveBeenCalledWith("start", null);
    expect(render).toHaveBeenCalledTimes(rendersBefore + 1);
    expect(busy.has("start")).toBe(false);
    expect(errs.get("start")).toBe(failure);
    expect(unresolved.get("start")).toBe("start-op");
    blocked = false;
    await failure.retry!();
    expect(request).toHaveBeenLastCalledWith(
      "run",
      expect.objectContaining({ request_id: expect.any(String) }),
      { idempotencyKey: "start-op" },
    );
    expect(request.mock.calls[1][1]).toEqual(request.mock.calls[0][1]);
    expect(unresolved.size).toBe(0);
  });

  it("retries a frozen create with its original id and keeps it on failure", async () => {
    const draft = { title: "Original", nested: { text: "First" } };
    const pending = new Map<string, { value: typeof draft; id: string }>();
    const build = vi.fn(() => draft);
    const makeId = vi.fn(() => "create-op");
    const create = vi
      .fn()
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValueOnce({ id: "record" });
    await expect(interactionKit.createOnce(pending, "new", build, makeId, create)).rejects.toThrow(
      "unavailable",
    );
    expect(pending.get("new")).toEqual({
      value: { title: "Original", nested: { text: "First" } },
      id: "create-op",
    });
    draft.title = "Edited";
    draft.nested.text = "Changed";
    const result = await interactionKit.createOnce(pending, "new", build, makeId, create);
    expect(create).toHaveBeenCalledTimes(2);
    expect(create.mock.calls[1]).toEqual([
      { title: "Original", nested: { text: "First" } },
      { idempotencyKey: "create-op" },
    ]);
    expect(result).toEqual({
      doc: { id: "record" },
      value: { title: "Original", nested: { text: "First" } },
    });
    expect(build).toHaveBeenCalledOnce();
    expect(makeId).toHaveBeenCalledOnce();
    expect(pending.has("new")).toBe(false);
  });

  it("uses a 26 KiB record budget beneath the 30 KiB rules guard", () => {
    expect(interactionKit.RECORD_BUDGET).toBe(26624);
    expect(interactionKit.RECORD_BUDGET).toBeLessThan(30720);
  });

  it.each(["receipt", "rejection"])(
    "retire observed creates before a late %s can revive them",
    async (outcome) => {
      const entry = { id: "created", observed: false };
      const pending: Record<string, typeof entry> = { target: entry };
      let finish!: (value: unknown) => void;
      let fail!: (error: Error) => void;
      const request = interactionKit.settlePendingCreate(
        pending,
        "target",
        () =>
          new Promise((resolve, reject) => {
            finish = resolve;
            fail = reject;
          }),
        String,
      );
      expect(interactionKit.retireObservedCreate(entry, "different")).toBe(false);
      expect(interactionKit.retireObservedCreate(entry, "created")).toBe(true);
      delete pending.target;
      if (outcome === "receipt") finish({ id: "created" });
      else fail(new Error("late failure"));
      expect(await request).toBeNull();
      expect(pending.target).toBeUndefined();
    },
  );

  it("does not replay a create whose pending entry was already observed", async () => {
    const entry = { id: "record", value: { title: "Kept" }, observed: false };
    const pending = new Map([["target", entry]]);
    const create = vi.fn();
    expect(interactionKit.retireObservedCreate(entry, "record")).toBe(true);
    expect(
      await interactionKit.createOnce(
        pending,
        "target",
        () => entry.value,
        () => "another",
        create,
      ),
    ).toBeNull();
    expect(create).not.toHaveBeenCalled();
  });

  it("retains uncertain creates but retires a first definite refusal", async () => {
    const pending: Record<string, { id: string; uncertain?: boolean }> = {
      target: { id: "record" },
    };
    await expect(
      interactionKit.settlePendingCreate(
        pending,
        "target",
        async () => {
          throw Object.assign(new Error("invalid"), { code: "INVALID_ARGUMENT" });
        },
        String,
      ),
    ).rejects.toMatchObject({ code: "INVALID_ARGUMENT" });
    expect(pending.target).toBeUndefined();
    pending.target = { id: "record" };
    await expect(
      interactionKit.settlePendingCreate(
        pending,
        "target",
        async () => {
          throw Object.assign(new Error("offline"), { code: "UNAVAILABLE" });
        },
        () => "offline",
      ),
    ).rejects.toThrow("may have succeeded");
    expect(pending.target.uncertain).toBe(true);
    await expect(
      interactionKit.settlePendingCreate(
        pending,
        "target",
        async () => {
          throw Object.assign(new Error("invalid"), { code: "INVALID_ARGUMENT" });
        },
        () => "refused",
      ),
    ).rejects.toThrow("may have succeeded");
    expect(pending.target.id).toBe("record");
  });

  it("refuses oversized UTF-8 params before sending while keeping the draft", async () => {
    const request = vi.fn().mockResolvedValue({ actionId: "ok" });
    const { tools, errs } = actionHarness(request);
    const draft = { text: "🙂".repeat(2100) };
    const empty = { text: "" };
    const room = interactionKit.SPACE_ACTION_PARAMS_BUDGET - interactionKit.jsonBytes(empty);
    const atLimit = "🙂".repeat(Math.floor(room / 4)) + "x".repeat(room % 4);
    expect(interactionKit.jsonBytes({ text: atLimit })).toBe(8064);
    expect(interactionKit.actionPayloadOver({ text: atLimit })).toBeNull();
    expect(interactionKit.actionPayloadOver({ text: atLimit + "x" })).toEqual({
      count: 1,
      unit: "byte",
    });
    expect(interactionKit.actionPayloadOver({ text: "🙂🙂🙂" }, ["text", 2])).toEqual({
      count: 1,
      unit: "character",
    });
    await tools.act("note", "other", draft);
    expect(request).not.toHaveBeenCalled();
    expect(draft.text).toBe("🙂".repeat(2100));
    expect(errs.get("note")?.message).toContain("too long");
    await tools.act("note", "other", { text: atLimit });
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("reconciles an uncertain request only with matching terminal progress", () => {
    const request = {
      name: "evaluate",
      requestId: "request-a",
      params: JSON.stringify({ request_id: "request-a", text: "hello" }),
      startedAt: 1,
      seen: new Set(["old"]),
      binding: { targetId: "target", createdAt: "created" },
    };
    const unresolved = new Map([["start", "operation-a"]]);
    const unresolvedTargets = new Map([["start", "target"]]);
    const unresolvedRequests = new Map([["start", request]]);
    const errs = new Map();
    const tools = interactionKit.createActionTools({
      client: { agent: { watch: () => ({ dispose() {} }) } },
      actions: new Map(),
      tracked: [],
      recent: [],
      busy: new Set(),
      unresolved,
      unresolvedTargets,
      unresolvedRequests,
      errs,
      scheduleRender: () => {},
      isDisabled: () => false,
      isProtected: () => true,
      blockedKey: "discard",
      openStatuses: ["pending", "running"],
      sameTarget: (binding: { targetId: string }) => binding.targetId === "target",
    });
    const progress = {
      id: "new",
      action: "evaluate",
      status: "done",
      params: { text: "hello", request_id: "request-a" },
    };
    expect(
      tools.reconcileUnresolved([{ ...progress, params: { text: "hello", request_id: "other" } }]),
    ).toBe(false);
    expect(tools.reconcileUnresolved([{ ...progress, status: "running" }])).toBe(false);
    expect(tools.reconcileUnresolved([{ ...progress, id: "old" }])).toBe(false);
    expect(unresolved.has("start")).toBe(true);
    expect(tools.reconcileUnresolved([progress])).toBe(true);
    expect(unresolved.size).toBe(0);
    expect(unresolvedTargets.size).toBe(0);
    expect(unresolvedRequests.size).toBe(0);
    expect(errs.get("start")).toBeDefined();
  });

  it("does not allow a disabled confirmation to drop its action", () => {
    const action = vi.fn();
    const clear = vi.fn();
    const disabled = interactionKit.confirmInline(
      node,
      clear,
      () => {},
      "Sure?",
      "Confirm",
      action,
      true,
    );
    (disabled.querySelector("button") as HTMLButtonElement).click();
    expect(action).not.toHaveBeenCalled();
    expect(clear).not.toHaveBeenCalled();
    const enabled = interactionKit.confirmInline(
      node,
      clear,
      () => {},
      "Sure?",
      "Confirm",
      action,
      false,
    );
    (enabled.querySelector("button") as HTMLButtonElement).click();
    expect(action).toHaveBeenCalledOnce();
    expect(clear).toHaveBeenCalledOnce();
  });

  it("batches explicit watches, drops completed IDs and ignores a slower stale watch", () => {
    const { tools, watches, tracked, actions } = actionHarness(vi.fn());
    for (let i = 0; i < 43; i++) tools.track(`a${i}`);
    expect(
      watches.filter((watch) => watch.actionIds).every((watch) => watch.actionIds!.length <= 20),
    ).toBe(true);
    const beforeCompletion = watches.length;
    tools.mergeActions([{ id: "a0", action: "run", status: "done" }]);
    expect(watches.slice(beforeCompletion).every((watch) => !watch.actionIds?.includes("a0"))).toBe(
      true,
    );
    expect(tracked).not.toContain("a0");
    expect(watches.at(-1)?.actionIds).not.toContain("a0");
    tools.mergeActions([{ id: "a0", action: "run", status: "running" }]);
    expect(actions.get("a0")?.status).toBe("done");
    expect(tools.openAction("run")).toBeNull();
    expect(tools.lastTracked("run")?.status).toBe("done");
  });

  it("overlays fresh writes and deletions for 15 seconds before allowing a snapshot to win", () => {
    const doc = (id: string, updatedAt: string, version: string): FreshDoc => ({
      id,
      updatedAt,
      version,
      value: {},
    });
    const local = doc("a", "2026-01-02", "local");
    const stale = doc("a", "2026-01-01", "stale");
    const deleted = doc("b", "2026-01-01", "stale");
    const fresh = new Map<string, { doc: FreshDoc | null; until: number }>();
    interactionKit.markFresh(fresh, "records", "a", local, 0);
    interactionKit.markFresh(fresh, "records", "b", null, 0);
    const read = (now: number) =>
      interactionKit.mergeSnapshot(
        interactionKit.mergeKnown,
        new Map(),
        [stale, deleted],
        true,
        fresh,
        "records",
        now,
      );
    expect(read(14999).get("a")?.version).toBe("local");
    const newer = doc("a", "2026-01-03", "server");
    expect(
      interactionKit
        .mergeSnapshot(interactionKit.mergeKnown, new Map(), [newer], true, fresh, "records", 14999)
        .get("a")?.version,
    ).toBe("server");
    expect(read(15000).has("b")).toBe(false);
    expect(read(15001).get("a")?.version).toBe("stale");
    expect(read(15001).has("b")).toBe(true);
    expect(fresh.size).toBe(0);
  });

  it("retains records absent from incomplete snapshots but removes them from complete ones", () => {
    const doc: FreshDoc = { id: "old", version: "v1", updatedAt: "2026-01-01", value: {} };
    const known = new Map([[doc.id, doc]]);
    const fresh = new Map<string, { doc: FreshDoc | null; until: number }>();
    expect(
      interactionKit
        .mergeSnapshot(interactionKit.mergeKnown, known, [], false, fresh, "records", 0)
        .has("old"),
    ).toBe(true);
    expect(
      interactionKit
        .mergeSnapshot(interactionKit.mergeKnown, known, [], true, fresh, "records", 0)
        .has("old"),
    ).toBe(false);
  });

  it("drops oldest entries then shortens the newest at Unicode code-point boundaries", () => {
    const value = {
      padding: "x".repeat(interactionKit.RECORD_BUDGET - 98),
      notes: [{ text: "old" }, { text: "older" }],
    };
    const entry = { text: "😀".repeat(100) };
    interactionKit.fitTextList(value, "notes", entry, 50, interactionKit.RECORD_BUDGET, "No room");
    expect(value.notes).toEqual([entry]);
    expect(interactionKit.jsonBytes(value)).toBeLessThanOrEqual(interactionKit.RECORD_BUDGET);
    expect(entry.text.length).toBeGreaterThan(0);
    expect(entry.text).toMatch(/^(😀)+$/u);
    expect(
      interactionKit.jsonBytes({ ...value, notes: [{ text: entry.text + "😀" }] }),
    ).toBeGreaterThan(interactionKit.RECORD_BUDGET);
    const full = { padding: "x".repeat(interactionKit.RECORD_BUDGET), notes: [] };
    expect(interactionKit.jsonBytes({ ...full, notes: [{ text: "" }] })).toBeGreaterThan(
      interactionKit.RECORD_BUDGET,
    );
    expect(() =>
      interactionKit.fitTextList(
        full,
        "notes",
        { text: "new" },
        50,
        interactionKit.RECORD_BUDGET,
        "No room for note",
      ),
    ).toThrow("No room for note");
  });
});

interface TaskRecord {
  id: string;
  /** The record's version: a rewrite by the agent changes it. */
  version?: string;
  updatedAt?: string;
  value: {
    title: string;
    status: string;
    ask?: string;
    detail?: string;
    session_id?: string;
  };
}
interface PendingInput {
  readonly status: string;
  waits: (sessionId: string) => boolean;
  start: () => void;
  answer: (taskId: string, sessionId: string, button: Element) => Promise<void>;
  settled: (task: TaskRecord) => boolean;
  taskWaits: (task: TaskRecord, recordWaits: boolean) => boolean;
}
const taskKit = new Function(
  `${SPACE_INTERACTION_HELPERS}\n${SPACE_TASK_HELPERS}\nreturn { createTaskCards, createPendingInput, conversationCard, saveTextEntry };`,
)() as {
  createTaskCards: (options: unknown) => {
    needsPanel: (items: TaskRecord[]) => HTMLElement;
    tasksCard: (context: unknown) => HTMLElement;
  };
  createPendingInput: (
    client: unknown,
    errs: Map<string, { message: string }>,
    scheduleRender: () => void,
    msg: (error: unknown) => string,
  ) => PendingInput;
  conversationCard: (
    h: typeof node,
    open: Record<string, boolean>,
    render: () => void,
    rel: (s: string) => string,
    id: string,
    entries: { text: string; kind: string }[],
    afterGrid: boolean,
  ) => HTMLElement | null;
  saveTextEntry: (options: unknown) => Promise<boolean>;
};

/** A stand-in for Omnigent's sessions API: its report, and each Answer it was asked for. */
function fakeSessions({ canList = true }: { canList?: boolean } = {}) {
  const fake = {
    starts: 0,
    stopped: 0,
    listener: null as
      ((items: { sessionId: string }[], change?: { answeredSessionIds: string[] }) => void) | null,
    onError: null as ((error: Error) => void) | null,
    shown: [] as { sessionId: string; anchor: Element }[],
    show: (): Promise<{ answered: boolean }> => Promise.resolve({ answered: true }),
    client: {} as unknown,
  };
  fake.client = {
    sessions: {
      canList,
      onPendingInputChange: (
        listener: (
          items: { sessionId: string }[],
          change?: { answeredSessionIds: string[] },
        ) => void,
        onError: (error: Error) => void,
      ) => {
        fake.starts += 1;
        fake.listener = listener;
        fake.onError = onError;
        return () => {
          fake.stopped += 1;
        };
      },
      showPendingInput: (sessionId: string, options: { anchor: Element }) => {
        fake.shown.push({ sessionId, anchor: options.anchor });
        return fake.show();
      },
    },
  };
  return fake;
}

function taskCardsFor(
  tasks: TaskRecord[],
  pending: PendingInput,
  ui: Record<string, unknown> = {},
) {
  const needs = ["needs_approval", "needs_input", "blocked"];
  return taskKit.createTaskCards({
    h: node,
    ui,
    refAttrs: () => ({}),
    badge: (text: string) => node("span", {}, text),
    TASK: {
      needs_approval: ["Needs approval", "warn"],
      needs_input: ["Needs input", "warn"],
      blocked: ["Blocked", "serious"],
      running: ["Running", "accent"],
    },
    NEEDS: needs,
    md: (text: string) => node("p", {}, text),
    errLine: () => null,
    getTasks: () => [...tasks],
    getRelated: () => null,
    waiting: (task: TaskRecord) => pending.taskWaits(task, needs.includes(task.value.status)),
    rel: () => "now",
    openSessionBtn: (sessionId: string) =>
      sessionId ? node("button", { type: "button" }, "Open session") : null,
    detailsBox: () => null,
    pending,
  });
}

describe("task and conversation helpers", () => {
  afterEach(() => {
    document.body.replaceChildren();
    vi.restoreAllMocks();
  });

  it("keeps a draft on failed saving and clears it after retry", async () => {
    const drafts = { note: "Hello" };
    const save = vi
      .fn()
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValue(undefined);
    const run = async (_key: string, fn: () => Promise<void>) => {
      try {
        await fn();
        return true;
      } catch {
        return false;
      }
    };
    const options = {
      text: "Hello",
      draftId: "note",
      drafts,
      canWrite: true,
      run,
      key: "save",
      errorPrefix: "Failed",
      save,
    };
    expect(await taskKit.saveTextEntry(options)).toBe(false);
    expect(drafts.note).toBe("Hello");
    expect(await taskKit.saveTextEntry(options)).toBe(true);
    expect(drafts.note).toBe("");
  });

  it("keeps edits made while a draft is saving", async () => {
    const drafts = { note: "Original" };
    const run = async (_key: string, fn: () => Promise<void>) => {
      await fn();
      return true;
    };
    await taskKit.saveTextEntry({
      text: "Original",
      draftId: "note",
      drafts,
      canWrite: true,
      run,
      key: "save",
      errorPrefix: "Failed",
      save: async () => {
        drafts.note = "Edited";
      },
    });
    expect(drafts.note).toBe("Edited");
  });

  it.each([
    {
      status: "blocked",
      ask: undefined,
      detail: "Waiting on a review",
      disclosure: false,
      question: "Waiting on a review",
    },
    {
      status: "blocked",
      ask: "   ",
      detail: "Waiting on a review",
      disclosure: false,
      question: "Waiting on a review",
    },
    {
      status: "blocked",
      ask: "How can this move?",
      detail: "Waiting on a review",
      disclosure: true,
      question: "How can this move?",
    },
    {
      status: "needs_input",
      ask: "   ",
      detail: "More context",
      disclosure: true,
      question: "More context",
    },
  ])(
    "shows ask or detail appropriately for $status",
    ({ status, ask, detail, disclosure, question }) => {
      const task: TaskRecord = { id: "t1", value: { title: "Choose", status, ask, detail } };
      const panel = taskCardsFor(
        [task],
        taskKit.createPendingInput(null, new Map(), () => {}, String),
      ).needsPanel([task]);
      document.body.append(panel);
      expect(panel.textContent).toContain(question);
      expect(Boolean(panel.querySelector("details"))).toBe(disclosure);
      if (!disclosure) expect(panel.textContent?.match(/Waiting on a review/g)).toHaveLength(1);
    },
  );

  it.each([
    { session_id: "w1", line: "Open its session to see what it needs." },
    { session_id: undefined, line: "No question was recorded for this task." },
  ])("explains a waiting task that has no ask text", ({ session_id, line }) => {
    const task: TaskRecord = {
      id: "t1",
      value: { title: "Task 90", status: "needs_input", ask: "", session_id },
    };
    const panel = taskCardsFor(
      [task],
      taskKit.createPendingInput(null, new Map(), () => {}, String),
    ).needsPanel([task]);
    document.body.append(panel);
    expect(panel.textContent).toContain("Task 90");
    expect(panel.textContent).toContain(line);
  });

  it("offers Answer only for a task whose session Omnigent reports waiting", async () => {
    const sessions = fakeSessions();
    const render = vi.fn();
    const errs = new Map<string, { message: string }>();
    const pending = taskKit.createPendingInput(sessions.client, errs, render, String);
    const tasks: TaskRecord[] = [
      { id: "t1", value: { title: "Deploy", status: "needs_approval", session_id: "w1" } },
      { id: "t2", value: { title: "Choose", status: "needs_input", session_id: "w2" } },
    ];
    const draw = () => {
      document.body.replaceChildren(taskCardsFor(tasks, pending).needsPanel(tasks));
    };
    draw();
    // Nothing is watched, and nothing asked of the viewer, until they click.
    expect(pending.status).toBe("off");
    expect(sessions.starts).toBe(0);
    expect(document.querySelectorAll('[id^="answer-"]')).toHaveLength(0);
    (document.getElementById("show-answers") as HTMLButtonElement).click();
    expect(pending.status).toBe("watching");
    sessions.listener!([{ sessionId: "w1" }]);
    draw();
    expect(document.getElementById("answer-t1")).not.toBeNull();
    expect(document.getElementById("needs-t1")?.textContent).toContain("Awaiting response");
    expect(document.getElementById("answer-t2")).toBeNull();
    expect(document.getElementById("needs-t2")?.textContent).toContain(
      "Blocked · open its session to answer",
    );
    expect(document.getElementById("show-answers")).toBeNull();

    const answer = document.getElementById("answer-t1") as HTMLButtonElement;
    answer.click();
    expect(sessions.shown).toEqual([{ sessionId: "w1", anchor: answer }]);
    await vi.waitFor(() => expect(render).toHaveBeenCalled());
    expect(errs.size).toBe(0);
  });

  it("says why Answer failed, and offers the click again after the viewer refuses", async () => {
    const sessions = fakeSessions();
    sessions.show = () => Promise.reject(new Error("That session isn't waiting for an answer."));
    const errs = new Map<string, { message: string }>();
    const pending = taskKit.createPendingInput(
      sessions.client,
      errs,
      () => {},
      (error) => (error as Error).message,
    );
    pending.start();
    sessions.listener!([{ sessionId: "w1" }]);
    await pending.answer("t1", "w1", document.body);
    expect(errs.get("answer:t1")?.message).toBe(
      "Could not show what it asks: That session isn't waiting for an answer.",
    );
    sessions.onError!(new Error("not allowed"));
    expect(pending.status).toBe("denied");
    expect(sessions.stopped).toBe(1);
    expect(pending.waits("w1")).toBe(false);
    const task: TaskRecord = { id: "t1", value: { title: "Deploy", status: "needs_approval" } };
    document.body.replaceChildren(taskCardsFor([task], pending).needsPanel([task]));
    expect(document.body.textContent).toContain("This space can't see your sessions");
    (document.getElementById("show-answers") as HTMLButtonElement).click();
    expect(sessions.starts).toBe(2);
  });

  it("points to each session where the host can't say which ones wait", () => {
    const pending = taskKit.createPendingInput(
      fakeSessions({ canList: false }).client,
      new Map(),
      () => {},
      String,
    );
    expect(pending.status).toBe("unsupported");
    const task: TaskRecord = {
      id: "t1",
      value: { title: "Deploy", status: "needs_approval", session_id: "w1" },
    };
    document.body.replaceChildren(taskCardsFor([task], pending).needsPanel([task]));
    expect(document.getElementById("show-answers")).toBeNull();
    expect(document.body.textContent).toContain("Blocked · open its session to answer");
    expect(document.querySelector("button")?.textContent).toBe("Open session");
  });

  it("jumps from a waiting task in the list to its Answer", () => {
    const sessions = fakeSessions();
    const pending = taskKit.createPendingInput(sessions.client, new Map(), () => {}, String);
    pending.start();
    sessions.listener!([{ sessionId: "w1" }]);
    const task: TaskRecord = {
      id: "t1",
      value: { title: "Blocked", status: "blocked", session_id: "w1" },
    };
    const cards = taskCardsFor([task], pending);
    const scroll = vi.spyOn(window, "scrollTo").mockImplementation(() => {});
    document.body.append(cards.needsPanel([task]), cards.tasksCard(null));
    const unblock = [...document.querySelectorAll("button")].find(
      (button) => button.textContent === "Unblock",
    );
    unblock!.click();
    expect(scroll).toHaveBeenCalledOnce();
    expect(document.activeElement?.id).toBe("answer-t1");
  });

  it("shows the latest three entries and keeps expansion across re-renders", () => {
    const open: Record<string, boolean> = {};
    const entries = [1, 2, 3, 4, 5].map((n) => ({ text: `Note ${n}`, kind: "feedback" }));
    const draw = () => {
      document.body.replaceChildren(
        taskKit.conversationCard(node, open, draw, () => "now", "record", entries, false)!,
      );
    };
    draw();
    expect(document.querySelectorAll(".item")).toHaveLength(3);
    expect(document.body.textContent).not.toContain("Note 2");
    (document.querySelector("button") as HTMLButtonElement).click();
    expect(document.querySelectorAll(".item")).toHaveLength(5);
    draw();
    expect(document.querySelector("button")?.textContent).toBe("Show fewer");
    (document.querySelector("button") as HTMLButtonElement).click();
    expect(document.querySelectorAll(".item")).toHaveLength(3);
  });
});

describe("task guide sections", () => {
  it("preserves the full Hill climber guide byte-for-byte", () => {
    expect(createHash("sha256").update(HILL_CLIMBER_GUIDE).digest("hex")).toBe(
      "b67cf5b6ef2e0514a0ff24dc45ce0d6f1865b0902d3ee7c34c4534e759b8b6b9",
    );
  });

  it("builds neutral sections for a PR shepherd with the full routing and timer rules", () => {
    const guide = [
      ...waitingOnPersonGuide(),
      ...workingInParallelGuide({
        coordinator: "shepherd",
        sharedRecords: "`pull_requests`",
        workerIntro: "Assign each review to a worker with its own task.",
        additionalBullets: ["Check the PR's review status."],
      }),
      ...checkingForStallsGuide({
        templateName: "PR shepherd",
        coordinator: "shepherd",
        workUnit: "PR",
        startCondition: "starts or resumes",
        stopCondition: "is paused, stopped or done",
        staleSigns: "tasks `running` with no update for over an hour",
      }),
    ].join("\n");
    expect(guide).not.toMatch(/climb|hypothes|series|measure|winner|planned|hill climber/i);
    for (const fact of [
      "sys_timer_set",
      "3600",
      "repeat",
      "sys_timer_cancel",
      "stall_timer_id",
      "durable",
      "sys_session_send",
      "AskUserQuestion",
      "needs_approval",
      "needs_input",
      "blocked",
    ])
      expect(guide).toContain(fact);
    expect(guide).toContain("PR shepherd's stall check");
    expect(guide).toContain("one session, the shepherd, writes `pull_requests`");
    expect(guide).toContain("the PR starts or resumes");
    expect(guide).toContain("the shepherd session must not own it");
    expect(guide).toContain("a child session's timer is kept only in that runner");
    expect(guide).toContain("sys_session_send only reaches direct children");
    expect(guide).toContain("cancel the timer and omit `stall_timer_id`");
    expect(guide).toContain("Check the PR's review status.");
  });

  it("keeps an explicit approval question apart from a tool's permission prompt", () => {
    const waiting = waitingOnPersonGuide().join("\n");
    expect(waiting).toContain(
      "ask an explicit approve-or-reject question before running it, whatever the session's permission mode",
    );
    expect(waiting).toContain("a tool's own permission prompt is not the approval");
    expect(waiting).toContain(
      "re-read the task and the records it depends on before acting: if the task was skipped or withdrawn, or what it acts on finished meanwhile, do not act on the answer",
    );
  });

  it("leaves optional slots empty and never rewrites supplied prose or code spans", () => {
    const extra = "Keep `loop`, `series`, and hypotheses as written.";
    const waiting = waitingOnPersonGuide().join("\n");
    const parallel = workingInParallelGuide({
      coordinator: "reviewer",
      sharedRecords: "`records`",
      additionalBullets: [extra],
    }).join("\n");
    const stall = checkingForStallsGuide({
      templateName: "Review",
      coordinator: "reviewer",
      workUnit: "request",
      startCondition: "starts",
      stopCondition: "is done",
    }).join("\n");
    expect(waiting).toContain(
      '`session_id` to the asking session. The task then shows in "Waiting on you"',
    );
    expect(parallel).toContain(
      "- Workers update their own tasks; one session, the reviewer, writes `records`.",
    );
    expect(parallel).toContain(extra);
    expect(stall).toContain("check records against reality: an ended or idle reviewer");
    expect(stall).not.toContain("reality: ,");
  });
});

const bindingKit = new Function(
  `${SPACE_BINDING_HELPERS}; return { recordBinding, sameRecordBinding, randomId };`,
)() as {
  recordBinding: (
    doc: { id: string; createdAt?: string } | null,
    revision: number | null,
  ) => { targetId: string | null; createdAt: string | null; revision: number | null };
  sameRecordBinding: (
    binding: unknown,
    doc: { id: string; createdAt?: string } | null,
    revision: number | null,
  ) => boolean;
  randomId: (prefix: string) => string;
};

describe("record bindings", () => {
  it("binds requests to record identity, creation time and plan revision", () => {
    const doc = { id: "target", createdAt: "2026-01-01" };
    const binding = bindingKit.recordBinding(doc, 1);
    expect(bindingKit.sameRecordBinding(binding, doc, 1)).toBe(true);
    expect(bindingKit.sameRecordBinding(binding, { ...doc, id: "other" }, 1)).toBe(false);
    expect(bindingKit.sameRecordBinding(binding, { ...doc, createdAt: "2026-01-02" }, 1)).toBe(
      false,
    );
    expect(bindingKit.sameRecordBinding(binding, doc, 2)).toBe(false);
  });
});

const chartKit = new Function(
  `${SPACE_CHART_HELPERS}; return { niceTicks, metricChartBounds, metricChartReferences };`,
)() as {
  niceTicks: (lo: number, hi: number, count: number) => number[];
  metricChartBounds: (values: number[]) => { lo: number; hi: number; scale: number };
  metricChartReferences: (values: {
    baseline?: number;
    target?: number;
    threshold?: number;
  }) => { v: number; label: string; dash: string }[];
};

describe("bounded metric chart helpers", () => {
  it.each([
    [7, 7],
    [1, 1 + Number.EPSILON],
    [1e300, 1e300 + 1e290],
  ])("bounds ticks for constant and near-equal values %s and %s", (left, right) => {
    const { lo, hi, scale } = chartKit.metricChartBounds([left, right]);
    expect(Number.isFinite(lo) && Number.isFinite(hi) && Number.isFinite(scale)).toBe(true);
    expect(hi).toBeGreaterThan(lo);
    const ticks = chartKit.niceTicks(lo, hi, 5);
    expect(ticks.length).toBeLessThanOrEqual(7);
    expect(ticks.every(Number.isFinite)).toBe(true);
  });
  it("produces baseline, target and threshold reference lines", () => {
    expect(
      chartKit
        .metricChartReferences({ baseline: 1, target: 2, threshold: 3 })
        .map((ref) => ref.label),
    ).toEqual(["Baseline", "Target", "Threshold"]);
    expect(chartKit.metricChartReferences({ baseline: 0 }).map((ref) => ref.v)).toEqual([0]);
  });
});

describe("latest action", () => {
  const row = (id: string, requestedAt: string | null, status: string, params = {}): ActionRow => ({
    id,
    action: "evaluate",
    status,
    requestedAt,
    params,
  });

  it("picks the newest request by time, not by arrival order", () => {
    const { tools } = actionHarness(() => Promise.reject(new Error("unused")));
    tools.mergeActions([
      row("late", "2026-12-02T10:02:00Z", "failed"),
      row("early", "2026-12-02T10:01:00Z", "done"),
    ]);
    expect(tools.latestAction(["evaluate"])?.id).toBe("late");
  });

  it("lets a later success supersede an earlier failure", () => {
    const { tools } = actionHarness(() => Promise.reject(new Error("unused")));
    tools.mergeActions([
      row("failed", "2026-12-02T10:01:00Z", "failed"),
      row("done", "2026-12-02T10:03:00Z", "done"),
    ]);
    expect(tools.latestAction(["evaluate"])?.status).toBe("done");
  });

  it("skips actions that belong to another target", () => {
    const { tools } = actionHarness(() => Promise.reject(new Error("unused")));
    tools.mergeActions([
      row("mine", "2026-12-02T10:01:00Z", "failed", { climb_id: "c1" }),
      row("theirs", "2026-12-02T10:05:00Z", "failed", { climb_id: "c2" }),
    ]);
    expect(
      tools.latestAction(["evaluate"], (action: ActionRow) => action.params?.climb_id === "c1")?.id,
    ).toBe("mine");
  });

  it("falls back to arrival order when a request has no time", () => {
    const { tools } = actionHarness(() => Promise.reject(new Error("unused")));
    tools.mergeActions([row("first", null, "failed"), row("second", null, "done")]);
    expect(tools.latestAction(["evaluate"])?.id).toBe("second");
  });

  it("returns nothing when no action has one of the names", () => {
    const { tools } = actionHarness(() => Promise.reject(new Error("unused")));
    tools.mergeActions([row("only", "2026-12-02T10:01:00Z", "failed")]);
    expect(tools.latestAction(["revise"])).toBeNull();
  });

  it("sorts a request this page just sent after an older failure", async () => {
    const { tools, actions } = actionHarness(() => Promise.resolve({ actionId: "receipt-1" }));
    tools.mergeActions([row("old", "2000-01-01T00:00:00Z", "failed")]);
    await tools.act("eval", "evaluate", { climb_id: "c1" }, undefined, undefined, false, undefined);
    expect(actions.get("receipt-1")?.requestedAt).toBeTruthy();
    expect(tools.latestAction(["evaluate"])?.id).toBe("receipt-1");
  });
});

describe("createPendingInput settlement", () => {
  const task = (id: string, version: string, status: string, sessionId = "w1"): TaskRecord => ({
    id,
    version,
    value: { title: id, status, session_id: sessionId },
  });
  // Omnigent's report: the sessions still waiting, and which of the previous ones were answered.
  const report = (
    sessions: ReturnType<typeof fakeSessions>,
    waiting: string[],
    answered: string[] = [],
  ) =>
    sessions.listener!(
      waiting.map((sessionId) => ({ sessionId })),
      {
        answeredSessionIds: answered,
      },
    );
  const started = () => {
    const sessions = fakeSessions();
    const pending = taskKit.createPendingInput(sessions.client, new Map(), () => {}, String);
    pending.start();
    return { sessions, pending };
  };
  const answeredLabel = () =>
    (document.body.textContent ?? "").split("Answered · the agent is continuing").length - 1;

  it("settles a waiting -> answered transition, and clears on record rewrite or restart", () => {
    const { sessions, pending } = started();
    const taskV1 = task("t1", "v1", "needs_input");
    report(sessions, ["w1"]);
    // Rendered while it waited; both reports then arrive before the next render reads taskWaits.
    expect(pending.taskWaits(taskV1, true)).toBe(true);
    report(sessions, [], ["w1"]);
    expect(pending.taskWaits(taskV1, true)).toBe(false);
    expect(pending.settled(taskV1)).toBe(true);

    // Rewriting the task record to a new version clears settlement.
    const taskV2 = task("t1", "v2", "needs_input");
    expect(pending.settled(taskV2)).toBe(false);
    expect(pending.taskWaits(taskV2, true)).toBe(true);

    // Asking again on the same session clears prior settlement; switching sessions does too.
    expect(pending.settled(taskV1)).toBe(true);
    report(sessions, ["w1"]);
    expect(pending.settled(taskV1)).toBe(false);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
    report(sessions, [], ["w1"]);
    expect(pending.settled(taskV1)).toBe(true);
    const switched = task("t1", "v1", "needs_input", "w2");
    expect(pending.settled(switched)).toBe(false);
    expect(pending.taskWaits(switched, true)).toBe(true);

    // Confirming an answer after an intermediate empty in-flight report still settles the task.
    report(sessions, ["w1"]);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
    report(sessions, []);
    expect(pending.settled(taskV1)).toBe(false);
    report(sessions, [], ["w1"]);
    expect(pending.settled(taskV1)).toBe(true);

    // Permission failure + watch restart resets prior settlement both before and after the first report.
    sessions.onError!(new Error("denied"));
    expect(pending.status).toBe("denied");
    pending.start();
    expect(pending.settled(taskV1)).toBe(false);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
    report(sessions, []);
    expect(pending.settled(taskV1)).toBe(false);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
  });

  it("does not settle a record rewritten before the first read after the clear", () => {
    const { sessions, pending } = started();
    report(sessions, ["w1"]);
    expect(pending.taskWaits(task("t1", "v1", "needs_input"), true)).toBe(true);
    report(sessions, [], ["w1"]);
    // The agent rewrites the record before the queued render reads it.
    const rewritten = task("t1", "v2", "needs_input");
    expect(pending.settled(rewritten)).toBe(false);
    expect(pending.taskWaits(rewritten, true)).toBe(true);
  });

  it("never settles a record version the viewer did not render while its session waited", () => {
    const { sessions, pending } = started();
    report(sessions, ["w1"]);
    // Waiting and answered before any render: the version seen then is unknown.
    report(sessions, [], ["w1"]);
    const taskV1 = task("t1", "v1", "needs_input");
    expect(pending.settled(taskV1)).toBe(false);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
  });

  it("keeps a task on its record when its waiting session leaves the loaded window unanswered", () => {
    const { sessions, pending } = started();
    const taskV1 = task("t1", "v1", "needs_input");
    report(sessions, ["w1"]);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
    // Pushed out of the sidebar's loaded rows while its request is still open: not an answer.
    report(sessions, []);
    expect(pending.settled(taskV1)).toBe(false);
    expect(pending.taskWaits(taskV1, true)).toBe(true);
    expect(pending.waits("w1")).toBe(false);
    document.body.replaceChildren(taskCardsFor([taskV1], pending).tasksCard(null));
    expect(document.body.textContent).not.toContain("Answered");
    expect(document.body.textContent).toContain("Needs input ↑");
  });

  it("never relabels a done, skipped, or failed task that shares the answered session", () => {
    const { sessions, pending } = started();
    const open = task("t1", "v1", "needs_input");
    const done = task("t2", "v1", "done");
    const skipped = task("t3", "v1", "skipped");
    const failed = task("t4", "v1", "failed");
    report(sessions, ["w1"]);
    expect(pending.taskWaits(failed, false)).toBe(false);
    for (const item of [open, done, skipped, failed]) {
      pending.taskWaits(item, item.value.status === "needs_input");
    }
    report(sessions, [], ["w1"]);
    expect(pending.settled(open)).toBe(true);
    expect(pending.settled(done)).toBe(false);
    expect(pending.settled(skipped)).toBe(false);
    expect(pending.settled(failed)).toBe(false);
    expect(pending.taskWaits(done, false)).toBe(false);
    expect(pending.taskWaits(failed, false)).toBe(false);
    document.body.replaceChildren(
      taskCardsFor([open, done, skipped, failed], pending).tasksCard(null),
    );
    expect(answeredLabel()).toBe(1);
    expect(document.body.textContent).toContain("done");
    expect(document.body.textContent).toContain("skipped");
    expect(document.body.textContent).toContain("failed");
  });
});
