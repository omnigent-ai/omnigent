import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import {
  childSessionInfoFromWire,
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
});

describe("a child list held for a tree row without sub-agents", () => {
  it("is not requested until its first sub-agent is pushed, then stays live", async () => {
    // WHY: a tree view asking every row for its children sent one request per
    // row; a row without sub-agents now waits for the push that names one.
    vi.mocked(authenticatedFetch).mockImplementation(
      async () => new Response(JSON.stringify({ data: [{ id: "conv_child", busy: false }] })),
    );
    const client = new QueryClient();
    const { result } = renderHook(
      () => useChildSessions("conv_parent", undefined, { fetchWhenEmpty: false }),
      {
        wrapper: ({ children }: PropsWithChildren) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    // A push for a list no row holds marks it stale without requesting it.
    act(() => refreshChildSessions(client, "conv_elsewhere"));
    await act(async () => {});
    expect(result.current.children).toEqual([]);
    expect(authenticatedFetch).not.toHaveBeenCalled();

    act(() => refreshChildSessions(client, "conv_parent"));
    await waitFor(() => expect(result.current.children.map((c) => c.id)).toEqual(["conv_child"]));
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);

    // With a row in it, the list refetches on a later push like any other.
    act(() => refreshChildSessions(client, "conv_parent"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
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
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/sessions/conv_parent/child_sessions");
  });
});
