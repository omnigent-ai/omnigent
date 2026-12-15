import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as WorkspaceChangedFiles from "./useWorkspaceChangedFiles";
import {
  usePullRequestChangedFiles,
  usePullRequestDiff,
  usePullRequestInfo,
  useUpdateSessionPr,
} from "./usePullRequests";

vi.mock("./useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspaceChangedFiles>()),
  useWorkspaceServeable: () => true,
}));

afterEach(() => vi.unstubAllGlobals());

it.each([
  { url: "https://github.com/team/project/pull/7", staleSelection: false },
  { url: "https://github.com/team/project/pull/7", staleSelection: true },
  { url: "https://gitlab.com/team/project/-/merge_requests/7", staleSelection: false },
  { url: "https://gitlab.com/team/project/-/merge_requests/7", staleSelection: true },
])(
  "does not refetch an unlinked URL while the panel switches selection: $url, stale=$staleSelection",
  async ({ url, staleSelection }) => {
    const empty = {
      object: "session.github.info",
      available: true,
      tracking_available: true,
      prs: [],
      pr: null,
    };
    const linked = {
      ...empty,
      selected_pr_url: url,
      prs: [
        {
          url,
          host: new URL(url).host,
          repository: "team/project",
          number: 7,
          relationship: "attached",
        },
      ],
    };
    let removed = false;
    const staleRequests: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const request = new URL(String(input), "http://localhost");
        if (init?.method === "POST") {
          removed = JSON.parse(String(init.body)).action === "remove";
        } else if (removed && request.searchParams.get("pr_url") === url) {
          staleRequests.push(request.href);
          return new Response("No longer tracked", { status: 502 });
        }
        const unlinked = { ...empty, ...(staleSelection ? { selected_pr_url: url } : {}) };
        return new Response(JSON.stringify(removed ? unlinked : linked), { status: 200 });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["github-info", "conv"], linked);
    client.setQueryData(["github-info", "conv", url], linked);
    const { result, rerender, unmount } = renderHook(
      ({ prUrl }: { prUrl?: string }) => ({
        info: usePullRequestInfo("conv", { prUrl }),
        update: useUpdateSessionPr("conv"),
      }),
      {
        initialProps: { prUrl: url as string | undefined },
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );

    await act(() => result.current.update.mutateAsync({ url, action: "remove" }));
    // React can render the observer before the panel commits its new selection.
    rerender({ prUrl: url });
    await waitFor(() => expect(result.current.info.isFetching).toBe(false));
    expect(staleRequests).toEqual([]);
    expect(result.current.info.data).toMatchObject(empty);
    expect(result.current.info.data?.selected_pr_url).toBeUndefined();

    rerender({ prUrl: undefined });
    await waitFor(() => expect(result.current.info.data).toMatchObject(empty));
    await act(() => result.current.update.mutateAsync({ url, action: "attach" }));
    rerender({ prUrl: url });
    await waitFor(() => expect(result.current.info.data?.selected_pr_url).toBe(url));
    expect(staleRequests).toEqual([]);
    unmount();
    client.clear();
  },
);

it("preserves changed-file incompleteness from the host response", async () => {
  const payload = {
    object: "list",
    data: [],
    has_more: true,
    warning: "The provider could not load every changed file.",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify(payload), { status: 200 })),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result } = renderHook(() => usePullRequestChangedFiles("conv", true), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });

  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(result.current.data).toEqual({ ...payload, available: true });
});

it("pins the changed-file list to the same revision as the diff", async () => {
  const url = "https://github.com/example/one/pull/42";
  const revision = `${"b".repeat(40)}:${"a".repeat(40)}`;
  const fetchMock = vi.fn(
    async () => new Response(JSON.stringify({ object: "list", data: [] }), { status: 200 }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result } = renderHook(
    () => ({
      changes: usePullRequestChangedFiles("conv", true, url, revision),
      diff: usePullRequestDiff("conv", true, url, revision),
    }),
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  );

  await waitFor(() =>
    expect(result.current.changes.isSuccess && result.current.diff.isSuccess).toBe(true),
  );
  const queries = fetchMock.mock.calls.map((call: unknown[]) => {
    const request = new URL(String(call[0]), "http://localhost");
    return [request.pathname.split("/").pop(), Object.fromEntries(request.searchParams)];
  });
  const pinned = { pr_url: url, base_sha: "b".repeat(40), head_sha: "a".repeat(40) };
  expect(queries).toEqual(
    expect.arrayContaining([
      ["changes", pinned],
      ["diff", pinned],
    ]),
  );
});

it("replaces the default selection and the removed PR's cached metadata", async () => {
  const url = "https://github.com/example/one/pull/42";
  const empty = { object: "session.github.info", tracking_available: true, prs: [] };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify(empty), { status: 200 })),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["github-info", "conv"], { selected_pr_url: url });
  client.setQueryData(["github-info", "conv", url], { selected_pr_url: url });
  const { result } = renderHook(() => useUpdateSessionPr("conv"), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await act(() => result.current.mutateAsync({ url, action: "remove" }));
  expect(client.getQueryData(["github-info", "conv"])).toMatchObject(empty);
  expect(client.getQueryData(["github-info", "conv", url])).toMatchObject(empty);
});

it("keeps the workspace's repo when an attach reply describes only the PR", async () => {
  const url = "https://github.com/example/other/pull/7";
  const workspaceRepo = { name_with_owner: "example/one", host: "github.com" };
  const attached = { object: "session.github.info", selected_pr_url: url, prs: [{ url }] };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify(attached), { status: 200 })),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["github-info", "conv"], {
    object: "session.github.info",
    prs: [],
    workspace_repo: workspaceRepo,
  });
  const { result } = renderHook(() => useUpdateSessionPr("conv"), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await act(() => result.current.mutateAsync({ url, action: "attach" }));
  expect(client.getQueryData(["github-info", "conv"])).toMatchObject({
    ...attached,
    workspace_repo: workspaceRepo,
  });
});

it("keeps a link to its own session when the panel switches sessions", async () => {
  const url = "https://github.com/example/one/pull/42";
  const linked = { object: "session.github.info", tracking_available: true, prs: [{ url }] };
  const other = { object: "session.github.info", tracking_available: true, prs: [] };
  let answer: (response: Response) => void = () => {};
  vi.stubGlobal(
    "fetch",
    vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          answer = resolve;
        }),
    ),
  );
  const client = new QueryClient();
  client.setQueryData(["github-info", "conv_2"], other);
  const { result, rerender } = renderHook(({ id }) => useUpdateSessionPr(id), {
    initialProps: { id: "conv_1" },
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  result.current.mutate({ url, action: "attach" });
  await waitFor(() => expect(result.current.isPending).toBe(true));

  rerender({ id: "conv_2" });
  expect(result.current.isIdle).toBe(true);
  answer(new Response(JSON.stringify(linked), { status: 200 }));

  await waitFor(() => expect(client.getQueryData(["github-info", "conv_1"])).toMatchObject(linked));
  expect(client.getQueryData(["github-info", "conv_2"])).toEqual(other);
});

it("does not restore an unlinked GitLab MR from an older host's stale selection", async () => {
  const url = "https://gitlab.com/team/project/-/merge_requests/7";
  const empty = {
    object: "session.github.info",
    available: true,
    provider: "gitlab",
    tracking_available: true,
    prs: [],
    pr: null,
    selected_pr_url: url,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify(empty), { status: 200 })),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result } = renderHook(() => useUpdateSessionPr("conv"), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await act(async () => {
    const response = await result.current.mutateAsync({ url, action: "remove" });
    expect(response.selected_pr_url).toBeUndefined();
  });
  expect(client.getQueryData(["github-info", "conv"])).toMatchObject({
    prs: [],
    selected_pr_url: undefined,
  });
  expect(client.getQueryData(["github-info", "conv", url])).toMatchObject({
    prs: [],
    selected_pr_url: undefined,
  });
});

describe("a link or unlink answered with only the session's PRs", () => {
  const first = "https://github.com/example/one/pull/42";
  const second = "https://github.com/example/two/pull/7";
  const details = {
    object: "session.github.info",
    available: true,
    tracking_available: true,
    selected_pr_url: first,
    prs: [{ url: first }],
    pr: { url: first, number: 42, title: "First" },
    workspace_repo: { name_with_owner: "example/one", host: "github.com" },
  };

  function render(answer: unknown) {
    const requests: { method?: string; body: unknown; url: string }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        requests.push({
          method: init?.method,
          body: init?.body ? JSON.parse(String(init.body)) : undefined,
          url: String(input),
        });
        return new Response(JSON.stringify(init?.method === "POST" ? answer : details), {
          status: 200,
        });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["github-info", "conv"], details);
    client.setQueryData(["github-info", "conv", first], details);
    const hook = renderHook(() => useUpdateSessionPr("conv"), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    return { client, requests, hook };
  }

  it("asks for the short answer and lists the new PR without reading any details again", async () => {
    const answer = {
      object: "session.github.info",
      reply: "association",
      tracking_available: true,
      selected_pr_url: second,
      prs: [{ url: first }, { url: second, title: "Second", state: "OPEN" }],
    };
    const { client, requests, hook } = render(answer);
    let linked: string | undefined;
    await act(async () => {
      linked = (await hook.result.current.mutateAsync({ url: second, action: "attach" }))
        .selected_pr_url;
    });
    expect(linked).toBe(second);
    expect(requests[0]).toMatchObject({
      method: "POST",
      body: { url: second, action: "attach", reply: "association" },
    });
    for (const key of [
      ["github-info", "conv"],
      ["github-info", "conv", first],
    ]) {
      expect(client.getQueryData(key)).toMatchObject({
        pr: details.pr,
        workspace_repo: details.workspace_repo,
        selected_pr_url: first,
        prs: answer.prs,
      });
      expect(client.getQueryState(key)?.isInvalidated).toBe(false);
    }
    // The new PR's own entry isn't faked from the short answer; its query reads it.
    expect(client.getQueryData(["github-info", "conv", second])).toBeUndefined();
    expect(requests).toHaveLength(1);
  });

  it("drops a selection the unlink removed", async () => {
    const answer = {
      object: "session.github.info",
      reply: "association",
      tracking_available: true,
      prs: [],
    };
    const { client, hook } = render(answer);
    await act(() => hook.result.current.mutateAsync({ url: first, action: "remove" }));
    const root = client.getQueryData<{ selected_pr_url?: string; prs: unknown[]; pr: unknown }>([
      "github-info",
      "conv",
    ]);
    expect(root?.prs).toEqual([]);
    expect(root?.selected_pr_url).toBeUndefined();
    expect(root?.pr).toBeNull();
    expect(root).toMatchObject({ workspace_repo: details.workspace_repo });
    // The removed PR's entry stays as it was until the panel switches selection.
    expect(client.getQueryData(["github-info", "conv", first])).toEqual(details);
    expect(client.getQueryState(["github-info", "conv", first])?.isInvalidated).toBe(false);
  });

  it("still caches an older server's whole-panel answer", async () => {
    const full = { ...details, selected_pr_url: second, prs: [{ url: first }, { url: second }] };
    const { client, hook } = render(full);
    await act(() => hook.result.current.mutateAsync({ url: second, action: "attach" }));
    expect(client.getQueryData(["github-info", "conv", second])).toMatchObject({
      selected_pr_url: second,
    });
  });
});

describe("a short link answer and the panel's own reads", () => {
  const first = "https://github.com/example/one/pull/42";
  const second = "https://github.com/example/two/pull/7";
  const details = (title: string) => ({
    object: "session.github.info",
    available: true,
    tracking_available: true,
    selected_pr_url: first,
    prs: [{ url: first }],
    pr: { url: first, number: 42, title },
  });
  const short = {
    object: "session.github.info",
    reply: "association",
    tracking_available: true,
    selected_pr_url: second,
    prs: [{ url: first }, { url: second }],
  };

  it("redoes a read the link interrupted", async () => {
    let reads = 0;
    let releaseFirstRead: () => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method === "POST") return new Response(JSON.stringify(short), { status: 200 });
        reads += 1;
        if (reads === 2) {
          // The read in flight when the link answers; the link's cancel interrupts it.
          await new Promise<void>((resolve) => {
            releaseFirstRead = resolve;
            init?.signal?.addEventListener("abort", () => resolve());
          });
        }
        return new Response(JSON.stringify(details(`Read ${reads}`)), { status: 200 });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(
      () => ({ info: usePullRequestInfo("conv"), update: useUpdateSessionPr("conv") }),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await waitFor(() => expect(result.current.info.data?.pr?.title).toBe("Read 1"));
    void result.current.info.refetch();
    await waitFor(() => expect(reads).toBe(2));

    await act(() => result.current.update.mutateAsync({ url: second, action: "attach" }));
    releaseFirstRead();
    // The interrupted read runs again and brings fresh details, not the cached ones.
    await waitFor(() =>
      expect(
        client.getQueryData<{ pr: { title: string } }>(["github-info", "conv"])?.pr.title,
      ).toBe("Read 3"),
    );
    expect(reads).toBe(3);
  });

  it("restarts a PR's first read that the link interrupted", async () => {
    let releaseFirst: () => void = () => {};
    let detailReads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method === "POST") return new Response(JSON.stringify(short), { status: 200 });
        const prUrl = new URL(String(input), "http://localhost").searchParams.get("pr_url");
        if (prUrl === first) {
          detailReads += 1;
          // The row's first read is still out when the link answers.
          if (detailReads === 1) {
            await new Promise<void>((resolve) => {
              releaseFirst = resolve;
              init?.signal?.addEventListener("abort", () => resolve());
            });
          }
        }
        return new Response(JSON.stringify(details(`Read ${detailReads}`)), { status: 200 });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(
      () => ({
        row: usePullRequestInfo("conv", { prUrl: first }),
        update: useUpdateSessionPr("conv"),
      }),
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
    await waitFor(() => expect(detailReads).toBe(1));
    expect(client.getQueryData(["github-info", "conv", first])).toBeUndefined();

    await act(() => result.current.update.mutateAsync({ url: second, action: "attach" }));
    releaseFirst();
    await waitFor(() =>
      expect(
        client.getQueryData<{ pr: { title: string } }>(["github-info", "conv", first])?.pr.title,
      ).toBe("Read 2"),
    );
  });

  it("keeps when each entry's details were read", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify(short), { status: 200 })),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const readAt = Date.now() - 60_000;
    client.setQueryData(["github-info", "conv"], details("Old"), { updatedAt: readAt });
    client.setQueryData(["github-info", "conv", first], details("Old"), { updatedAt: readAt });
    const { result } = renderHook(() => useUpdateSessionPr("conv"), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(() => result.current.mutateAsync({ url: second, action: "attach" }));
    for (const key of [
      ["github-info", "conv"],
      ["github-info", "conv", first],
    ]) {
      expect(client.getQueryData(key)).toMatchObject({ prs: short.prs });
      // A stored state checked since then still supersedes these details.
      expect(client.getQueryState(key)?.dataUpdatedAt).toBe(readAt);
    }
  });

  it("reads the panel again when a short answer lists no PRs", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        const answer = init?.method === "POST" ? { ...short, prs: undefined } : details("Read");
        return new Response(JSON.stringify(answer), { status: 200 });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["github-info", "conv"], details("Cached"));
    const { result } = renderHook(() => useUpdateSessionPr("conv"), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(() => result.current.mutateAsync({ url: second, action: "attach" }));
    expect(client.getQueryState(["github-info", "conv"])?.isInvalidated).toBe(true);
  });
});
