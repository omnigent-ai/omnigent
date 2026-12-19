import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { getSessionParent } from "@/lib/sessionHost";
import {
  childSessionInfoFromWire,
  childSessionsQueryKey,
  fetchChildSessions,
  refreshChildSessions,
  useChildSessions,
  useDescendantSession,
  type ChildSessionWire,
} from "./useChildSessions";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
}));

function wrapper({ children }: PropsWithChildren) {
  return (
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      {children}
    </QueryClientProvider>
  );
}

beforeEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
});

describe("childSessionInfoFromWire", () => {
  const SPARSE: ChildSessionWire = {
    id: "conv_child",
    title: "researcher:auth",
    tool: "researcher",
    session_name: "auth",
    current_task_status: null,
    busy: false,
  };

  it("fills in the optional fields an older server leaves out", () => {
    expect(childSessionInfoFromWire(SPARSE)).toEqual({
      ...SPARSE,
      task_summary: null,
      labels: {},
      last_task_error: null,
      last_message_preview: null,
      pending_elicitations_count: 0,
      routed_model: null,
    });
  });

  it("keeps a whole error, drops a partial one, and leaves a descendant's position out", () => {
    const failed = { code: "runner_lost", message: "The runner stopped." };
    const row = { ...SPARSE, last_task_error: failed, parent_session_id: "conv_root", depth: 2 };
    const info = childSessionInfoFromWire(row);
    expect(info.last_task_error).toEqual(failed);
    expect(info).not.toHaveProperty("parent_session_id");
    expect(info).not.toHaveProperty("depth");
    const partial = { code: "runner_lost", message: "" };
    expect(childSessionInfoFromWire({ ...SPARSE, last_task_error: partial }).last_task_error).toBe(
      null,
    );
  });
});

describe("useChildSessions", () => {
  const mountParent = (client: QueryClient) =>
    renderHook(() => useChildSessions("parent"), {
      wrapper: ({ children }: PropsWithChildren) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });

  it("does not fetch child sessions for a provisional conversation", () => {
    const { result } = renderHook(() => useChildSessions("temp:pending-create"), { wrapper });

    expect(result.current.children).toEqual([]);
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("follows every page of direct children", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
      const after = new URL(String(input), "http://test.local").searchParams.get("after");
      const page =
        after === null
          ? { data: [{ id: "conv_new", busy: false }], last_id: "conv_new", has_more: true }
          : { data: [{ id: "conv_old", busy: true }], has_more: false };
      return new Response(JSON.stringify(page));
    });
    const { result } = renderHook(() => useChildSessions("conv_parent"), { wrapper });

    await waitFor(() => expect(result.current.children.map((c) => c.id)).toHaveLength(2));
    expect(result.current.children.map((c) => [c.id, c.busy])).toEqual([
      ["conv_new", false],
      ["conv_old", true],
    ]);
    expect(vi.mocked(authenticatedFetch).mock.calls.map(([input]) => input)).toEqual([
      "/v1/sessions/conv_parent/child_sessions",
      "/v1/sessions/conv_parent/child_sessions?limit=100&after=conv_new",
    ]);
  });

  it("lists the children again once when a later page's cursor goes stale", async () => {
    let stale = true;
    vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
      const after = new URL(String(input), "http://test.local").searchParams.get("after");
      if (after === null) {
        return new Response(
          JSON.stringify({
            data: [{ id: "conv_new", busy: false }],
            last_id: "conv_new",
            has_more: true,
          }),
        );
      }
      if (stale) {
        stale = false;
        return new Response('{"error":{"code":"stale_cursor"}}', { status: 400 });
      }
      return new Response(JSON.stringify({ data: [{ id: "conv_old", busy: false }] }));
    });
    const { result } = renderHook(() => useChildSessions("conv_parent"), { wrapper });

    await waitFor(() => expect(result.current.children).toHaveLength(2));
    expect(result.current.children.map((c) => c.id)).toEqual(["conv_new", "conv_old"]);
    expect(authenticatedFetch).toHaveBeenCalledTimes(4);
  });

  it.each(["more rows", "stale cursor", "last page"])(
    "ignores a cancelled refresh whose transport still delivers %s",
    async (outcome) => {
      const controller = new AbortController();
      const request = vi.mocked(authenticatedFetch);
      request.mockResolvedValueOnce(
        Response.json({ data: [{ id: "abandoned" }], has_more: true, last_id: "abandoned" }),
      );
      request.mockImplementationOnce(async () => {
        controller.abort();
        return outcome === "stale cursor"
          ? Response.json({ error: { code: "stale_cursor" } }, { status: 400 })
          : Response.json({ data: [], has_more: outcome === "more rows", last_id: "older" });
      });
      request.mockImplementation(async () => Response.json({ data: [] }));

      await expect(fetchChildSessions("parent", controller.signal)).rejects.toMatchObject({
        name: "AbortError",
      });
      expect(request).toHaveBeenCalledTimes(2);
      expect(request.mock.calls.map(([, init]) => init?.signal)).toEqual([
        controller.signal,
        controller.signal,
      ]);
      expect(getSessionParent("abandoned")).toBeNull();
    },
  );

  it("stops a superseded poll but lets the replacement finish across navigation", async () => {
    const client = new QueryClient();
    const key = childSessionsQueryKey("parent");
    client.setQueryData(key, []);
    const request = vi.mocked(authenticatedFetch);
    let finishOld!: (response: Response) => void;
    let finishNew!: (response: Response) => void;
    const oldRead = new Promise<Response>((resolve) => {
      finishOld = resolve;
    });
    const newRead = new Promise<Response>((resolve) => {
      finishNew = resolve;
    });
    request.mockReturnValueOnce(oldRead).mockReturnValueOnce(newRead);
    const first = mountParent(client);
    const second = mountParent(client);
    const poll = client.refetchQueries({ queryKey: key });
    expect(request).toHaveBeenCalledTimes(1);
    first.unmount();
    expect(request.mock.calls[0]![1]?.signal?.aborted).toBe(false);

    act(() => refreshChildSessions(client, "parent"));
    expect(request.mock.calls[0]![1]?.signal?.aborted).toBe(true);
    second.unmount();
    expect(request.mock.calls[1]![1]?.signal?.aborted).toBe(false);
    finishOld(Response.json({ data: [{ id: "obsolete" }], has_more: true, last_id: "obsolete" }));
    finishNew(Response.json({ data: [{ id: "spawned" }] }));
    await poll;
    await waitFor(() => expect(client.isFetching({ queryKey: key })).toBe(0));

    const { result } = mountParent(client);
    expect(result.current.children[0]?.id).toBe("spawned");
    expect(request).toHaveBeenCalledTimes(2);
    expect(result.current.error).toBeNull();
    expect(getSessionParent("obsolete")).toBeNull();
    expect(getSessionParent("spawned")).toBe("parent");
  });

  it("shares the initial read when the shell unmounts before the chat subscribes", async () => {
    const client = new QueryClient();
    let finish!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    mountParent(client).unmount();
    const { result } = mountParent(client);
    finish(Response.json({ data: [{ id: "child" }] }));
    await waitFor(() => expect(result.current.children[0]?.id).toBe("child"));
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  });
});

describe("a child list held for a tree row without sub-agents", () => {
  const oneChild = async () =>
    new Response(JSON.stringify({ data: [{ id: "conv_child", busy: false }] }));
  const held = (client: QueryClient) =>
    renderHook(() => useChildSessions("conv_parent", undefined, { fetchWhenEmpty: false }), {
      wrapper: ({ children }: PropsWithChildren) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });

  it("is not requested until a push names its first sub-agent, then stays live", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(oneChild);
    const client = new QueryClient();
    const { result, rerender } = held(client);
    // A push for a list no row holds requests nothing.
    act(() => refreshChildSessions(client, "conv_elsewhere"));
    await act(async () => {});
    expect(authenticatedFetch).not.toHaveBeenCalled();
    // Tree views compare lists by identity, so a list without rows keeps one.
    const empty = result.current.children;
    rerender();
    expect(result.current.children).toBe(empty);

    act(() => refreshChildSessions(client, "conv_parent"));
    await waitFor(() => expect(result.current.children.map((c) => c.id)).toEqual(["conv_child"]));
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);

    // With a row in it, the list refetches on a later push like any other.
    act(() => refreshChildSessions(client, "conv_parent"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
  });

  it("is requested on mount when the push arrived before its row was drawn", async () => {
    // A sub-agent can spawn its own before the list that adds its row has loaded.
    vi.mocked(authenticatedFetch).mockImplementation(oneChild);
    const client = new QueryClient();
    refreshChildSessions(client, "conv_parent");
    expect(authenticatedFetch).not.toHaveBeenCalled();

    const { result } = held(client);

    await waitFor(() => expect(result.current.children.map((c) => c.id)).toEqual(["conv_child"]));
  });
});

describe("useDescendantSession", () => {
  it("fetches the direct-child list when it is not cached", async () => {
    // WHY: a mirrored card can mount before anything loaded the ancestor's
    // child list; the lookup must fetch it rather than stay unlabeled.
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          object: "list",
          data: [
            {
              id: "conv_child",
              title: "researcher:auth",
              task_summary: "Investigate auth flow",
              tool: "researcher",
              session_name: "auth",
              current_task_status: "in_progress",
              busy: true,
            },
          ],
        }),
      ),
    );
    const { result } = renderHook(() => useDescendantSession("conv_parent", "conv_child"), {
      wrapper,
    });

    expect(result.current).toBeNull();
    await waitFor(() => expect(result.current?.task_summary).toBe("Investigate auth flow"));
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/sessions/conv_parent/child_sessions", {
      signal: expect.any(AbortSignal),
    });
  });
});
