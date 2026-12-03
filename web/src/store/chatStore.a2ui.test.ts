import type * as IdentityModule from "@/lib/identity";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FIXTURE_INSTANCE_ID, mutationItem } from "@/a2ui/testFixtures";
import { a2uiSurfaceIndexFor, outOfWindowOpenSurfaces, type OpenSurface } from "@/lib/a2uiSurfaces";
import { INITIAL_WINDOW_ITEMS } from "@/lib/sessionsApi";
import { parseEvent } from "@/lib/sse";

import { handleSessionEvent, startStreamPump, useChatStore } from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import {
  defaultFetchHandler,
  fetchMock,
  holdNextSessionSnapshot,
  mockResponse,
  pushableStream,
  seedOpenSurfaces,
  seedSessionItems,
  seedSessionSnapshot,
  userMessage,
  type StreamSink,
} from "./chatStore.testHarness";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

const SESSION = "conv_a2ui";

const isOpenSurface = (openSurfaces: readonly OpenSurface[], instanceId: string) =>
  openSurfaces.some((surface) => surface.instanceId === instanceId);

const openSurfaceWire = (overrides: Record<string, unknown> = {}) => ({
  instance_id: FIXTURE_INSTANCE_ID,
  surface_id: "booking",
  anchor_item_id: "item_rev1",
  revision: 1,
  title: "Booking form",
  producer: { kind: "tool", name: "my-agent" },
  interactive: true,
  waiter_open: false,
  action_cursor: 0,
  consumed_component_ids: [],
  ...overrides,
});

const filler = (count: number) =>
  Array.from({ length: count }, (_, idx) => userMessage(`resp_${idx}`, `message ${idx}`));

function conversation() {
  return conversationRegistry.peek(SESSION)!.getState();
}

describe("chatStore A2UI hydration", () => {
  it("lists an open surface whose anchor is outside the loaded window", async () => {
    seedSessionSnapshot(SESSION, filler(3));
    seedOpenSurfaces(SESSION, [openSurfaceWire()]);

    await useChatStore.getState().switchTo(SESSION);

    const state = conversation();
    expect(outOfWindowOpenSurfaces(state.a2uiOpenSurfaces, state.blocks)).toEqual([
      expect.objectContaining({
        instanceId: FIXTURE_INSTANCE_ID,
        title: "Booking form",
      }),
    ]);
  });

  it("renders the surface inline once an older page brings its anchor", async () => {
    const window = filler(INITIAL_WINDOW_ITEMS);
    seedSessionSnapshot(SESSION, window);
    seedSessionItems(SESSION, [mutationItem({ revision: 1 }), ...window]);
    seedOpenSurfaces(SESSION, [openSurfaceWire()]);

    await useChatStore.getState().switchTo(SESSION);
    expect(
      outOfWindowOpenSurfaces(conversation().a2uiOpenSurfaces, conversation().blocks),
    ).toHaveLength(1);

    await useChatStore.getState().loadMoreHistory();

    const state = conversation();
    expect(outOfWindowOpenSurfaces(state.a2uiOpenSurfaces, state.blocks)).toEqual([]);
    expect(state.blocks[0]).toMatchObject({ type: "a2ui_surface", ctx: { itemId: "item_rev1" } });
    expect(a2uiSurfaceIndexFor(state).record(FIXTURE_INSTANCE_ID)?.appliedThrough).toBe(1);
  });

  it("adds an accepted action's component to the consumed list", async () => {
    seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
    seedOpenSurfaces(SESSION, [openSurfaceWire()]);
    await useChatStore.getState().switchTo(SESSION);

    const event = parseEvent("a2ui.action.accepted", {
      type: "a2ui.action.accepted",
      instance_id: FIXTURE_INSTANCE_ID,
      action_id: "a".repeat(32),
      component_id: "submit",
      revision: 1,
      action_cursor: 4,
    });
    handleSessionEvent(event!, SESSION);

    expect(conversation().a2uiOpenSurfaces).toEqual([
      expect.objectContaining({ consumedComponentIds: ["submit"] }),
    ]);
  });

  it("keys consumed components by the accepted action's revision", async () => {
    seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 }), mutationItem({ revision: 2 })]);
    seedOpenSurfaces(SESSION, [
      openSurfaceWire({ revision: 2, action_cursor: 1, consumed_component_ids: ["cancel"] }),
    ]);
    await useChatStore.getState().switchTo(SESSION);
    const accepted = (revision: number, componentId: string, cursor: number) =>
      parseEvent("a2ui.action.accepted", {
        type: "a2ui.action.accepted",
        instance_id: FIXTURE_INSTANCE_ID,
        action_id: "a".repeat(32),
        component_id: componentId,
        revision,
        action_cursor: cursor,
      })!;
    expect(conversation().a2uiOpenSurfaces[0]).toMatchObject({
      consumedRevision: 2,
      consumedComponentIds: ["cancel"],
    });

    handleSessionEvent(accepted(3, "submit", 2), SESSION);
    expect(conversation().a2uiOpenSurfaces[0]).toMatchObject({
      consumedRevision: 3,
      consumedComponentIds: ["submit"],
    });

    // A late event for an earlier revision consumes nothing at the current one.
    handleSessionEvent(accepted(2, "other", 3), SESSION);
    expect(conversation().a2uiOpenSurfaces[0]).toMatchObject({
      consumedRevision: 3,
      consumedComponentIds: ["submit"],
    });
  });

  it("opens a surface created live after the snapshot, and closes it on a close item", async () => {
    seedSessionSnapshot(SESSION, filler(1));
    await useChatStore.getState().switchTo(SESSION);

    const live = (revision: number, closed: boolean) =>
      parseEvent("response.output_item.done", {
        item: mutationItem({ revision, closed, messages: [] }),
        response_id: "resp_1",
      })!;
    handleSessionEvent(live(1, false), SESSION);
    expect(isOpenSurface(conversation().a2uiOpenSurfaces, FIXTURE_INSTANCE_ID)).toBe(true);

    handleSessionEvent(live(2, true), SESSION);
    expect(isOpenSurface(conversation().a2uiOpenSurfaces, FIXTURE_INSTANCE_ID)).toBe(false);
  });

  it("keeps a closed surface closed when its creation is delivered again", async () => {
    seedSessionSnapshot(SESSION, filler(1));
    await useChatStore.getState().switchTo(SESSION);
    const live = (revision: number, closed: boolean) =>
      parseEvent("response.output_item.done", {
        item: mutationItem({ revision, closed, messages: [] }),
        response_id: "resp_1",
      })!;

    handleSessionEvent(live(1, false), SESSION);
    handleSessionEvent(live(2, true), SESSION);
    handleSessionEvent(live(1, false), SESSION);

    expect(isOpenSurface(conversation().a2uiOpenSurfaces, FIXTURE_INSTANCE_ID)).toBe(false);
  });

  describe("while the bind snapshot is in flight", () => {
    // Live events must land after the read has gone out to race it.
    const snapshotRequested = () =>
      vi.waitFor(() => {
        const urls = fetchMock.mock.calls.map(([input]) => String(input));
        expect(urls.some((url) => url.startsWith(`/v1/sessions/${SESSION}?`))).toBe(true);
      });
    const live = (instanceId: string, revision: number, closed: boolean) =>
      parseEvent("response.output_item.done", {
        item: mutationItem({ instance_id: instanceId, revision, closed, messages: [] }),
        response_id: "resp_1",
      })!;

    it("reads the snapshot once more when bind couldn't list the open forms", async () => {
      seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
      seedOpenSurfaces(SESSION, null);
      const release = holdNextSessionSnapshot(SESSION);
      const binding = useChatStore.getState().switchTo(SESSION);

      // The held read was built with the registry unreadable; it reads again later.
      await snapshotRequested();
      seedOpenSurfaces(SESSION, [openSurfaceWire()]);
      release();
      await binding;

      await vi.waitFor(() =>
        expect(isOpenSurface(conversation().a2uiOpenSurfaces, FIXTURE_INSTANCE_ID)).toBe(true),
      );
    });

    const acceptedFor = (instanceId: string) =>
      parseEvent("a2ui.action.accepted", {
        type: "a2ui.action.accepted",
        instance_id: instanceId,
        action_id: "a".repeat(32),
        component_id: "submit",
        revision: 1,
        action_cursor: 1,
      })!;

    it("drops a held submit for a form the snapshot doesn't list, and clears the held list", async () => {
      seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
      seedOpenSurfaces(SESSION, [openSurfaceWire()]);
      const release = holdNextSessionSnapshot(SESSION);
      const binding = useChatStore.getState().switchTo(SESSION);

      await snapshotRequested();
      handleSessionEvent(acceptedFor("not_listed"), SESSION);
      release();
      await binding;

      expect(isOpenSurface(conversation().a2uiOpenSurfaces, "not_listed")).toBe(false);
      expect(conversation().a2uiUnlistedAccepts).toEqual([]);
    });

    it("keeps held submits through a snapshot that couldn't list the forms", async () => {
      seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
      seedOpenSurfaces(SESSION, null);
      const release = holdNextSessionSnapshot(SESSION);
      const binding = useChatStore.getState().switchTo(SESSION);

      await snapshotRequested();
      handleSessionEvent(acceptedFor(FIXTURE_INSTANCE_ID), SESSION);
      release();
      await binding;

      expect(conversation().a2uiUnlistedAccepts).toEqual([
        { instanceId: FIXTURE_INSTANCE_ID, componentId: "submit", revision: 1 },
      ]);
    });

    it("keeps a submit accepted before the snapshot listed its form", async () => {
      seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
      seedOpenSurfaces(SESSION, [openSurfaceWire()]);
      const release = holdNextSessionSnapshot(SESSION);
      const binding = useChatStore.getState().switchTo(SESSION);

      // Another client submits while this one's snapshot, read before the submit, is held.
      await snapshotRequested();
      handleSessionEvent(
        parseEvent("a2ui.action.accepted", {
          type: "a2ui.action.accepted",
          instance_id: FIXTURE_INSTANCE_ID,
          action_id: "a".repeat(32),
          component_id: "submit",
          revision: 1,
          action_cursor: 1,
        })!,
        SESSION,
      );
      release();
      await binding;

      expect(conversation().a2uiOpenSurfaces).toEqual([
        expect.objectContaining({ consumedRevision: 1, consumedComponentIds: ["submit"] }),
      ]);
    });

    it("keeps a surface created live", async () => {
      seedSessionSnapshot(SESSION, filler(1));
      seedOpenSurfaces(SESSION, [openSurfaceWire({ instance_id: "listed" })]);
      const release = holdNextSessionSnapshot(SESSION);
      const binding = useChatStore.getState().switchTo(SESSION);

      await snapshotRequested();
      handleSessionEvent(live(FIXTURE_INSTANCE_ID, 1, false), SESSION);
      release();
      await binding;

      const open = conversation().a2uiOpenSurfaces.map((surface) => surface.instanceId);
      expect(open.sort()).toEqual([FIXTURE_INSTANCE_ID, "listed"].sort());
    });

    it("keeps a listed surface closed live closed", async () => {
      seedSessionSnapshot(SESSION, filler(1));
      seedOpenSurfaces(SESSION, [openSurfaceWire()]);
      const release = holdNextSessionSnapshot(SESSION);
      const binding = useChatStore.getState().switchTo(SESSION);

      await snapshotRequested();
      handleSessionEvent(live(FIXTURE_INSTANCE_ID, 2, true), SESSION);
      release();
      await binding;

      expect(isOpenSurface(conversation().a2uiOpenSurfaces, FIXTURE_INSTANCE_ID)).toBe(false);
    });
  });

  it("fetches an out-of-window surface's mutations into the session's index", async () => {
    seedSessionSnapshot(SESSION, filler(2));
    seedOpenSurfaces(SESSION, [openSurfaceWire({ revision: 2 })]);
    const mutationsUrl = `/v1/sessions/${SESSION}/a2ui/surfaces/${FIXTURE_INSTANCE_ID}/mutations`;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input) === mutationsUrl
        ? mockResponse({
            instance_id: FIXTURE_INSTANCE_ID,
            items: [mutationItem({ revision: 1 }), mutationItem({ revision: 2 })],
          })
        : defaultFetchHandler(input, init),
    );
    await useChatStore.getState().switchTo(SESSION);

    await useChatStore.getState().loadA2uiSurfaceMutations(FIXTURE_INSTANCE_ID);

    const state = conversation();
    const index = a2uiSurfaceIndexFor(state);
    expect(index.record(FIXTURE_INSTANCE_ID)?.appliedThrough).toBe(2);
    // Still out of the transcript window, so it stays pinned.
    expect(outOfWindowOpenSurfaces(state.a2uiOpenSurfaces, state.blocks)).toHaveLength(1);
  });
  it("sends one request for a surface's mutations while one is in flight", async () => {
    seedSessionSnapshot(SESSION, filler(2));
    seedOpenSurfaces(SESSION, [openSurfaceWire({ revision: 2 })]);
    const mutationsUrl = `/v1/sessions/${SESSION}/a2ui/surfaces/${FIXTURE_INSTANCE_ID}/mutations`;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input) === mutationsUrl
        ? mockResponse({ instance_id: FIXTURE_INSTANCE_ID, items: [mutationItem({ revision: 1 })] })
        : defaultFetchHandler(input, init),
    );
    await useChatStore.getState().switchTo(SESSION);
    const requests = () => fetchMock.mock.calls.filter(([input]) => String(input) === mutationsUrl);

    // The open-surfaces bar's click and the surface's gap check ask at once.
    const load = useChatStore.getState().loadA2uiSurfaceMutations;
    await Promise.all([load(FIXTURE_INSTANCE_ID), load(FIXTURE_INSTANCE_ID)]);
    expect(requests()).toHaveLength(1);

    // A later ask, such as a Retry, sends a new request.
    await load(FIXTURE_INSTANCE_ID);
    expect(requests()).toHaveLength(2);
  });

  it("keeps one copy of each fetched mutation when a surface is fetched twice", async () => {
    seedSessionSnapshot(SESSION, filler(2));
    seedOpenSurfaces(SESSION, [openSurfaceWire({ revision: 2 })]);
    const mutationsUrl = `/v1/sessions/${SESSION}/a2ui/surfaces/${FIXTURE_INSTANCE_ID}/mutations`;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input) === mutationsUrl
        ? mockResponse({
            instance_id: FIXTURE_INSTANCE_ID,
            items: [mutationItem({ revision: 1 }), mutationItem({ revision: 2 })],
          })
        : defaultFetchHandler(input, init),
    );
    await useChatStore.getState().switchTo(SESSION);

    await useChatStore.getState().loadA2uiSurfaceMutations(FIXTURE_INSTANCE_ID);
    await useChatStore.getState().loadA2uiSurfaceMutations(FIXTURE_INSTANCE_ID);

    expect(conversation().a2uiFetchedMutations.map((item) => item.revision)).toEqual([1, 2]);
  });

  it("records a failed mutation fetch without rejecting, and clears it on a successful retry", async () => {
    seedSessionSnapshot(SESSION, filler(2));
    seedOpenSurfaces(SESSION, [openSurfaceWire()]);
    const mutationsUrl = `/v1/sessions/${SESSION}/a2ui/surfaces/${FIXTURE_INSTANCE_ID}/mutations`;
    let fail = true;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input) === mutationsUrl
        ? fail
          ? mockResponse(
              { error: { code: "internal", message: "boom" } },
              { ok: false, status: 500 },
            )
          : mockResponse({
              instance_id: FIXTURE_INSTANCE_ID,
              items: [mutationItem({ revision: 1 })],
            })
        : defaultFetchHandler(input, init),
    );
    await useChatStore.getState().switchTo(SESSION);

    await expect(
      useChatStore.getState().loadA2uiSurfaceMutations(FIXTURE_INSTANCE_ID),
    ).resolves.toBeUndefined();
    expect(conversation().a2uiFetchFailures).toEqual([FIXTURE_INSTANCE_ID]);

    fail = false;
    await useChatStore.getState().loadA2uiSurfaceMutations(FIXTURE_INSTANCE_ID);
    expect(conversation().a2uiFetchFailures).toEqual([]);
    expect(conversation().a2uiFetchedMutations).toHaveLength(1);
  });
});

describe("chatStore A2UI reconnect", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof startStreamPump>[2];
  const getState = useChatStore.getState as unknown as Parameters<typeof startStreamPump>[3];

  function routeStreamOpens(): StreamSink[] {
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    return sinks;
  }

  async function drainAsync(turns = 25): Promise<void> {
    /* oxlint-disable no-await-in-loop */
    for (let turn = 0; turn < turns; turn += 1) await vi.advanceTimersByTimeAsync(1);
    /* oxlint-enable no-await-in-loop */
  }

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("recovers a submit another client made while the stream was down", async () => {
    seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
    seedOpenSurfaces(SESSION, [openSurfaceWire()]);
    await useChatStore.getState().switchTo(SESSION);
    useChatStore.getState().abortController?.abort();
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ abortController: controller });
    const loop = startStreamPump(SESSION, controller, setState, getState);
    await drainAsync();

    seedOpenSurfaces(SESSION, [
      openSurfaceWire({ action_cursor: 1, consumed_component_ids: ["submit"] }),
    ]);
    sinks[0]!.error();
    await drainAsync();

    expect(sinks).toHaveLength(2);
    expect(useChatStore.getState().a2uiOpenSurfaces).toEqual([
      expect.objectContaining({ consumedComponentIds: ["submit"] }),
    ]);
    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps the live forms when the reconnect snapshot couldn't read them", async () => {
    seedSessionSnapshot(SESSION, [mutationItem({ revision: 1 })]);
    seedOpenSurfaces(SESSION, [openSurfaceWire()]);
    await useChatStore.getState().switchTo(SESSION);
    useChatStore.getState().abortController?.abort();
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ abortController: controller });
    const loop = startStreamPump(SESSION, controller, setState, getState);
    await drainAsync();

    // A server whose registry read failed sends null, not an empty list.
    seedOpenSurfaces(SESSION, null);
    sinks[0]!.error();
    await drainAsync();

    expect(sinks).toHaveLength(2);
    expect(isOpenSurface(useChatStore.getState().a2uiOpenSurfaces, FIXTURE_INSTANCE_ID)).toBe(true);
    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await drainAsync(2);
    await loop;
  });
});
