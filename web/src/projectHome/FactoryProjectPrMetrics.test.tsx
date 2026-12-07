import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { factoryKeys, type FactoryMergedPrPage } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import { FactoryProjectPrMetrics } from "./FactoryProjectPrMetrics";

const PROJECT = "project";
const BASE = `/v1/projects/${PROJECT}/factory/beta`;
const PR = `${BASE}/merged-prs`;
const STATS = `${BASE}/line-stats`;
const FIRST = "https://github.com/example/repo/pull/7";
const SECOND = "https://github.com/example/repo/pull/8";
const SHA = "a".repeat(40);
type Reply = [number, unknown];

function page(
  urls: string[] = [],
  generation = "A",
  next: string | null = null,
): FactoryMergedPrPage {
  return {
    items: urls.map((url) => ({
      v: 1,
      url,
      merged_at: null,
      session_id: null,
      ticket_ids: [],
      ticket_count: 25,
    })),
    next_cursor: next,
    unreadable: 0,
    refresh: { complete: true, generation, count: 999, refreshed_at: 1_700_000_000 },
  };
}

function setup(
  respond: (url: URL, method: string) => Reply | Promise<Reply>,
  permissionLevel = LEVEL_READ,
  cached = false,
) {
  const requested: { path: string; method: string }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "https://example.test");
      const method = init?.method ?? "GET";
      requested.push({ path: `${url.pathname}${url.search}`, method });
      const [status, body] = await respond(url, method);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (cached) {
    client.setQueryData(factoryKeys.mergedPrs(PROJECT), {
      pages: [page([FIRST])],
      pageParams: [null],
    });
    client.setQueryData(factoryKeys.lineStats(PROJECT), {
      pages: [{ items: [], next_cursor: null, unreadable: 0 }],
      pageParams: [null],
    });
  }
  render(
    <QueryClientProvider client={client}>
      <FactoryProjectPrMetrics projectId={PROJECT} permissionLevel={permissionLevel} />
    </QueryClientProvider>,
  );
  return { client, requested };
}

const emptyStats: Reply = [200, { items: [], next_cursor: null, unreadable: 0 }];

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("loads lazily for a Viewer, keeps an empty page's cursor, and separates commit counts", async () => {
  const hiddenSessionPage = page([FIRST]);
  hiddenSessionPage.items[0].session_id = "hidden-session";
  const { requested } = setup((url) =>
    url.pathname === PR
      ? [
          200,
          url.searchParams.has("after")
            ? hiddenSessionPage
            : page(["ftp://example.test/pull/9"], "A", "next+page"),
        ]
      : [
          200,
          {
            items: [
              { v: 1, sha: SHA, added: 3, removed: 2, raw_added: 13, raw_removed: 12, files: 4 },
            ],
            next_cursor: null,
            unreadable: 1,
          },
        ],
  );
  expect(requested).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  const dialog = await screen.findByRole("dialog", { name: "Recorded PR metrics · Beta" });
  expect(await within(dialog).findByText(/0 visible PRs loaded/)).toBeInTheDocument();
  expect(dialog).toHaveTextContent("No visible merged pull requests in these pages.");
  expect(within(dialog).queryByRole("link")).toBeNull();
  fireEvent.click(await within(dialog).findByRole("button", { name: "Load more PRs" }));
  expect(await within(dialog).findByRole("link", { name: /example\/repo #7/ })).toHaveAttribute(
    "href",
    FIRST,
  );
  expect(dialog).toHaveTextContent("1 visible PR loaded");
  expect(dialog).not.toHaveTextContent("999");
  expect(dialog).toHaveTextContent("Recorded merge: Date unavailable · 25 linked tickets");
  expect(dialog).not.toHaveTextContent("1970");
  expect([...dialog.querySelectorAll("a")].map((link) => link.getAttribute("href"))).toEqual([
    FIRST,
  ]);
  expect(within(dialog).queryByRole("button", { name: "Rebuild PR list" })).toBeNull();
  const table = within(dialog).getByRole("table", { name: "Commit line counts" });
  expect(table).toHaveTextContent("Raw added");
  expect(within(table).getByRole("row", { name: /aaaaaaaaaaaa 3 2 13 12 4/ })).toBeInTheDocument();
  expect(dialog).toHaveTextContent("independent of individual PRs");
  expect(dialog).toHaveTextContent("Some commit reports could not be read");
  expect(requested.filter(({ path }) => path.startsWith(PR))).toEqual([
    { path: `${PR}?limit=50`, method: "GET" },
    { path: `${PR}?after=next%2Bpage&limit=50`, method: "GET" },
  ]);
  expect(requested.filter(({ path }) => path.startsWith(STATS))).toHaveLength(1);
});

it("paginates commit reports and retries a failed continuation independently of the PR list", async () => {
  let failContinuation = true;
  const { requested } = setup((url) => {
    if (url.pathname === PR) return [200, page([FIRST])];
    const later = url.searchParams.has("after");
    if (later && failContinuation) return [503, { error: { message: "Retry later" } }];
    return [
      200,
      {
        items: [
          {
            v: 1,
            sha: later ? "b".repeat(40) : SHA,
            added: 3,
            removed: 2,
            raw_added: 13,
            raw_removed: 12,
            files: 4,
          },
        ],
        next_cursor: later ? null : "stats+next",
        unreadable: 0,
      },
    ];
  });
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await screen.findByRole("link", { name: /example\/repo #7/ });
  await screen.findByRole("row", { name: /aaaaaaaaaaaa 3 2 13 12 4/ });
  fireEvent.click(screen.getByRole("button", { name: "Load more commit reports" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not update commit reports");
  expect(screen.getByRole("row", { name: /aaaaaaaaaaaa 3 2 13 12 4/ })).toBeInTheDocument();
  failContinuation = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry commit reports" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(await screen.findByRole("row", { name: /bbbbbbbbbbbb 3 2 13 12 4/ })).toBeInTheDocument();
  expect(screen.getByRole("row", { name: /aaaaaaaaaaaa 3 2 13 12 4/ })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Load more commit reports" })).toBeNull();
  expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  expect(requested.filter(({ path }) => path.startsWith(STATS)).map(({ path }) => path)).toEqual([
    `${STATS}?limit=50`,
    `${STATS}?after=stats%2Bnext&limit=50`,
    `${STATS}?after=stats%2Bnext&limit=50`,
  ]);
  expect(requested.filter(({ path }) => path.startsWith(PR))).toHaveLength(1);
});

it.each([200, 400])(
  "discards a changed snapshot (%i) and restarts without its cursor",
  async (status) => {
    let restarted = false;
    const { requested } = setup((url) => {
      if (url.pathname !== PR) return emptyStats;
      if (restarted) return [200, page([SECOND], "B")];
      if (status === 400 && url.searchParams.has("after"))
        return [400, { error: { code: "invalid_input", message: "Cursor generation changed" } }];
      return [
        200,
        url.searchParams.has("after")
          ? page([SECOND], "B", "unsafe-next")
          : page([FIRST], "A", "old-cursor"),
      ];
    });
    fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
    expect(await screen.findByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more PRs" }));
    expect(await screen.findByText(/This PR list needs to be reloaded/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /example\/repo/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more PRs" })).toBeNull();
    const reads = requested.length;
    await act(async () => {});
    expect(requested).toHaveLength(reads);
    restarted = true;
    fireEvent.click(screen.getByRole("button", { name: "Reload PR list" }));
    expect(await screen.findByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /example\/repo #7/ })).toBeNull();
    expect(requested.at(-1)?.path).toBe(`${PR}?limit=50`);
    expect(requested.some(({ path }) => path.includes("unsafe-next"))).toBe(false);
  },
);

it.each([null, { complete: false, generation: "A" }, { complete: true }])(
  "withholds an unproven snapshot without polling or exposing its next cursor: %j",
  async (refresh) => {
    const { requested } = setup((url) =>
      url.pathname === PR ? [200, { ...page([FIRST], "A", "hidden"), refresh }] : emptyStats,
    );
    fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
    expect(
      await screen.findByText(/The recorded PR list is incomplete or unavailable/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more PRs" })).toBeNull();
    await act(async () => {});
    expect(requested).toHaveLength(2);
  },
);

it.each([
  [401, "prs", 200],
  [403, "prs", 200],
  [404, "prs", 200],
  [403, "stats", 200],
  [403, "rebuild", 200],
  [404, "rebuild", 200],
  [404, "rebuild", 503],
] as const)(
  "hides cached content across remount after a %i refusal from %s (late read: %i)",
  async (status, source, lateStatus) => {
    let checkingStats = false;
    let finishMarker: (reply: Reply) => void = () => {};
    const marker = new Promise<Reply>((resolve) => {
      finishMarker = resolve;
    });
    const { client, requested } = setup(
      (url, method) => {
        let refused = source === "stats" && url.pathname === STATS;
        if (source === "prs") refused = url.pathname === PR;
        if (method === "POST") refused = source === "rebuild";
        if (refused) {
          return [status, { error: { code: "forbidden", message: "Unavailable" } }];
        }
        if (checkingStats && url.pathname === STATS) return marker;
        return url.pathname === PR ? [200, page([FIRST])] : emptyStats;
      },
      source === "rebuild" ? LEVEL_EDIT : LEVEL_READ,
      true,
    );
    client.setQueryData(factoryKeys.lineStats(PROJECT), {
      pages: [
        {
          items: [
            { v: 1, sha: SHA, added: 3, removed: 2, raw_added: 13, raw_removed: 12, files: 4 },
          ],
          next_cursor: null,
          unreadable: 0,
        },
      ],
      pageParams: [null],
    });
    fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
    expect(await screen.findByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /aaaaaaaaaaaa 3 2 13 12 4/ })).toBeInTheDocument();
    if (source === "rebuild") {
      checkingStats = true;
      void client.invalidateQueries({ queryKey: factoryKeys.lineStats(PROJECT), exact: true });
      await waitFor(() => expect(requested).toHaveLength(1));
      fireEvent.click(screen.getByRole("button", { name: "Rebuild PR list" }));
    } else {
      await act(async () => {
        await client.invalidateQueries({
          queryKey:
            source === "stats" ? factoryKeys.lineStats(PROJECT) : factoryKeys.mergedPrs(PROJECT),
          exact: true,
        });
      });
    }
    try {
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(screen.queryByRole("button", { name: "PR metrics · Beta" })).toBeNull();
      expect(screen.queryByRole("link")).toBeNull();
      expect(screen.queryByRole("table", { name: "Commit line counts" })).toBeNull();
      if (source === "rebuild") {
        expect(
          requested.filter(({ path, method }) => path.startsWith(PR) && method === "GET"),
        ).toEqual([]);
      }
      cleanup();
      render(
        <QueryClientProvider client={client}>
          <FactoryProjectPrMetrics projectId={PROJECT} permissionLevel={LEVEL_EDIT} />
        </QueryClientProvider>,
      );
      expect(screen.queryByRole("button", { name: "PR metrics · Beta" })).toBeNull();
    } finally {
      await act(async () =>
        finishMarker(
          lateStatus === 200 ? emptyStats : [503, { error: { message: "Retry later" } }],
        ),
      );
    }
    expect(screen.queryByRole("button", { name: "PR metrics · Beta" })).toBeNull();
    expect(screen.queryByRole("table", { name: "Commit line counts" })).toBeNull();
  },
);

it("retains a successful list on a transient failure and reloads explicitly", async () => {
  let failed = true;
  let failContinuation = true;
  let attempts = 0;
  const { client, requested } = setup(
    (url) => {
      if (url.pathname !== PR) return emptyStats;
      attempts += 1;
      if (failed || (url.searchParams.has("after") && failContinuation))
        return [503, { error: { message: "Retry later" } }];
      return [
        200,
        url.searchParams.has("after") ? page([FIRST]) : page([SECOND], "A", "next+page"),
      ];
    },
    LEVEL_READ,
    true,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await act(async () => {
    await client.invalidateQueries({ queryKey: factoryKeys.mergedPrs(PROJECT), exact: true });
  });
  expect(await screen.findByText(/Could not update the PR list/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry PR list" }));
  expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  await waitFor(() => {
    expect(attempts).toBe(2);
    expect(client.getQueryState(factoryKeys.mergedPrs(PROJECT))?.fetchStatus).toBe("idle");
  });
  expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  expect(screen.getByText(/Could not update the PR list/)).toBeInTheDocument();
  failed = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry PR list" }));
  expect(await screen.findByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /example\/repo #7/ })).toBeNull();
  const readsBeforeContinuation = requested.length;
  fireEvent.click(screen.getByRole("button", { name: "Load more PRs" }));
  expect(await screen.findByText(/Could not update the PR list/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
  failContinuation = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry PR list" }));
  expect(await screen.findByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
  expect(screen.queryByText(/Could not update the PR list/)).toBeNull();
  expect(requested.slice(readsBeforeContinuation)).toEqual([
    { path: `${PR}?after=next%2Bpage&limit=50`, method: "GET" },
    { path: `${PR}?after=next%2Bpage&limit=50`, method: "GET" },
  ]);
});

it("lets a Viewer retry a first-page cursor capacity conflict without rebuilding", async () => {
  let full = true;
  const { requested } = setup((url) => {
    if (url.pathname !== PR) return emptyStats;
    return full
      ? [409, { error: { code: "conflict", message: "Cursor capacity reached" } }]
      : [200, page([FIRST], "A", "available-cursor")];
  });
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  expect(
    await screen.findByText(/temporarily unavailable or has not been calculated/),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Rebuild PR list" })).toBeNull();
  full = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry PR list" }));
  expect(await screen.findByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Load more PRs" })).toBeInTheDocument();
  expect(requested.filter(({ path }) => path.startsWith(PR))).toEqual([
    { path: `${PR}?limit=50`, method: "GET" },
    { path: `${PR}?limit=50`, method: "GET" },
  ]);
});

it("uses the reloaded marker when another Editor finishes a local rebuild", async () => {
  let started = false;
  let finishedElsewhere = false;
  const { requested } = setup((url, method) => {
    if (url.pathname === `${PR}/refresh` && method === "POST") {
      started = true;
      return [200, { complete: false, building: true, progress: null }];
    }
    if (url.pathname !== PR) return emptyStats;
    const result = finishedElsewhere ? page([SECOND], "B") : page([FIRST]);
    return [
      200,
      { ...result, refresh: { ...result.refresh!, building: started && !finishedElsewhere } },
    ];
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await screen.findByRole("link", { name: /example\/repo #7/ });
  fireEvent.click(screen.getByRole("button", { name: "Rebuild PR list" }));
  expect(await screen.findByText(/Rebuild unfinished/)).toBeInTheDocument();
  await waitFor(() => expect(screen.getByRole("button", { name: "Reload PR list" })).toBeEnabled());
  finishedElsewhere = true;
  fireEvent.click(screen.getByRole("button", { name: "Reload PR list" }));
  expect(await screen.findByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
  expect(screen.queryByText(/Rebuild unfinished/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Continue rebuild" })).toBeNull();
  expect(screen.getByRole("button", { name: "Rebuild PR list" })).toBeEnabled();
  expect(requested.filter(({ method }) => method === "POST")).toHaveLength(1);
});

it.each([false, true])(
  "rechecks a refused rebuild and explicitly continues each build step (first build: %s)",
  async (firstBuild) => {
    let attempts = 0;
    let failRecheck = !firstBuild;
    const { requested } = setup((url, method) => {
      if (method === "POST") {
        attempts += 1;
        if (attempts === 1) return [503, { error: { message: "Interrupted" } }];
        if (attempts === 2)
          return [
            200,
            { complete: false, building: true, progress: { phase: "tickets", sources_read: 8 } },
          ];
        return [200, { ...page([], "B").refresh, building: false, progress: null }];
      }
      if (url.pathname !== PR) return emptyStats;
      if (attempts === 1 && failRecheck)
        return [503, { error: { message: "Recheck interrupted" } }];
      if (attempts >= 3) return [200, page([SECOND], "B")];
      if (firstBuild)
        return [
          409,
          {
            error: {
              code: "conflict",
              message: "This hasn't been calculated yet; an Editor can refresh it",
            },
          },
        ];
      return [200, { ...page([FIRST]), refresh: { ...page().refresh!, building: attempts > 0 } }];
    }, LEVEL_EDIT);
    fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
    if (firstBuild) {
      expect(
        await screen.findByText(/temporarily unavailable or has not been calculated/),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Retry PR list" })).toBeEnabled();
    } else {
      await screen.findByRole("link", { name: /example\/repo #7/ });
    }
    fireEvent.click(screen.getByRole("button", { name: "Rebuild PR list" }));
    expect(await screen.findByText(/Could not rebuild the PR list/)).toBeInTheDocument();
    if (!firstBuild) {
      expect(await screen.findByText(/Could not update the PR list/)).toBeInTheDocument();
      expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
      failRecheck = false;
      fireEvent.click(screen.getByRole("button", { name: "Retry PR list" }));
    }
    const retryName = firstBuild ? "Rebuild PR list" : "Continue rebuild";
    await waitFor(() => expect(screen.getByRole("button", { name: retryName })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: retryName }));
    expect(await screen.findByText(/Rebuild unfinished/)).toBeInTheDocument();
    const continueButton = screen.getByRole("button", { name: "Continue rebuild" });
    await waitFor(() => expect(continueButton).toBeEnabled());
    await act(async () => {});
    expect(attempts).toBe(2);
    if (!firstBuild)
      expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
    fireEvent.click(continueButton);
    expect(await screen.findByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /example\/repo #7/ })).toBeNull();
    expect(screen.queryByText(/Rebuild unfinished/)).toBeNull();
    expect(requested.filter(({ method }) => method === "POST")).toEqual([
      { path: `${PR}/refresh`, method: "POST" },
      { path: `${PR}/refresh`, method: "POST" },
      { path: `${PR}/refresh`, method: "POST" },
    ]);
  },
);
