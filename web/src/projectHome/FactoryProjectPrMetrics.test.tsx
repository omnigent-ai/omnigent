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
type Reply = [number, unknown, Record<string, string>?];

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
  respond: (url: URL, method: string, signal?: AbortSignal | null) => Reply | Promise<Reply>,
  permissionLevel = LEVEL_READ,
  cached = false,
  view: { embedded?: boolean; active?: boolean } = {},
) {
  const requested: { path: string; method: string }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "https://example.test");
      const method = init?.method ?? "GET";
      requested.push({ path: `${url.pathname}${url.search}`, method });
      const [status, body, headers = {}] = await respond(url, method, init?.signal);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json", ...headers },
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
  const rendered = render(
    <QueryClientProvider client={client}>
      <FactoryProjectPrMetrics projectId={PROJECT} permissionLevel={permissionLevel} {...view} />
    </QueryClientProvider>,
  );
  return { client, requested, ...rendered };
}

const emptyStats: Reply = [200, { items: [], next_cursor: null, unreadable: 0 }];

afterEach(() => {
  cleanup();
  vi.useRealTimers();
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
const NOT_BUILT: Reply = [
  409,
  {
    error: {
      code: "conflict",
      message: "This hasn't been calculated yet; an Editor can refresh it",
      building: false,
    },
  },
];
const BUILDING_WITHOUT_SNAPSHOT: Reply = [
  409,
  {
    error: {
      code: "conflict",
      message: "This hasn't been calculated yet; an Editor can refresh it",
      building: true,
    },
  },
];
const BUSY: Reply = [
  409,
  { error: { code: "refresh_busy", message: "A refresh is already running" } },
];
const FINISHED: Reply = [
  200,
  {
    complete: true,
    building: false,
    generation: "B",
    refreshed_at: 1_700_000_000,
    count: 1,
    progress: null,
  },
];
const stepped = (sourcesRead: number): Reply => [
  200,
  { complete: false, building: true, progress: { phase: "tickets", sources_read: sourcesRead } },
];
const rebuildPosts = (requested: { path: string; method: string }[]) =>
  requested.filter(({ method }) => method === "POST");
const rebuildButton = () =>
  screen.getByRole("button", { name: /^(Rebuild PR list|Continue rebuild)$/ });

/** Advances fake time, letting the replies and timers it starts settle. */
async function tick(ms = 0): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

it.each<[Reply, RegExp]>([
  [BUILDING_WITHOUT_SNAPSHOT, /^Building the PR list\.$/],
  [NOT_BUILT, /This PR list has not been built yet/],
])("reads the building flag of an unfinished first build: %j", async (reply, expected) => {
  setup((url) => (url.pathname === PR ? reply : emptyStats), LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  expect(await screen.findByText(expected)).toBeInTheDocument();
  expect(screen.queryByText(/temporarily unavailable/)).toBeNull();
  expect(screen.queryByText(/Could not update the PR list/)).toBeNull();
});

it("runs an unbuilt list's steps one after another from one click and publishes at the end", async () => {
  vi.useFakeTimers();
  let steps = 0;
  const { requested } = setup((url, method) => {
    if (method === "POST") {
      steps += 1;
      return steps < 3 ? stepped(steps * 8) : FINISHED;
    }
    if (url.pathname !== PR) return emptyStats;
    return steps < 3 ? NOT_BUILT : [200, page([SECOND], "B")];
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(screen.getByText(/Building the PR list · 8 sources read/)).toBeInTheDocument();
  await tick(1_000);
  expect(screen.getByText(/Building the PR list · 16 sources read/)).toBeInTheDocument();
  await tick(1_000);
  expect(rebuildPosts(requested)).toHaveLength(3);
  expect(screen.getByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
  expect(screen.queryByText(/Building the PR list/)).toBeNull();
});

it("pauses after thirty steps, and Continue runs further steps", async () => {
  vi.useFakeTimers();
  let posts = 0;
  const { requested } = setup((url, method) => {
    if (method === "POST") {
      posts += 1;
      return posts === 31 ? FINISHED : stepped(posts);
    }
    if (url.pathname !== PR) return emptyStats;
    return posts > 30 ? [200, page([SECOND], "B")] : BUILDING_WITHOUT_SNAPSHOT;
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick(40_000);
  expect(rebuildPosts(requested)).toHaveLength(30);
  expect(screen.getByText("Paused after 30 steps — Continue")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeEnabled();
  await tick(120_000);
  expect(rebuildPosts(requested)).toHaveLength(30);
  fireEvent.click(rebuildButton());
  await tick();
  expect(rebuildPosts(requested)).toHaveLength(31);
  expect(screen.getByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
});

it("pauses at ninety seconds even while a step response is still pending", async () => {
  vi.useFakeTimers();
  let posts = 0;
  const { requested } = setup(async (url, method) => {
    if (method === "POST") {
      posts += 1;
      if (posts > 1)
        return new Promise<Reply>(() => {
          // Never settles: the budget must end the step.
        });
      await new Promise((resolve) => {
        setTimeout(resolve, 40_000);
      });
      return stepped(1);
    }
    return url.pathname === PR ? BUILDING_WITHOUT_SNAPSHOT : emptyStats;
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick(40_000);
  await tick(1_000);
  expect(rebuildPosts(requested)).toHaveLength(2);
  await tick(48_000);
  expect(screen.getByRole("button", { name: "Rebuilding…" })).toBeDisabled();
  await tick(1_000);
  expect(screen.getByText("Paused after 1 step — Continue")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeEnabled();
  await tick(120_000);
  expect(rebuildPosts(requested)).toHaveLength(2);
});

it("Stop sends no further step, and unmount sends none either", async () => {
  vi.useFakeTimers();
  const { requested } = setup(
    (url, method) =>
      method === "POST" ? stepped(4) : url.pathname === PR ? BUILDING_WITHOUT_SNAPSHOT : emptyStats,
    LEVEL_EDIT,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(screen.getByRole("button", { name: "Rebuilding…" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  await tick(10_000);
  expect(rebuildPosts(requested)).toHaveLength(1);
  expect(screen.getByText("Stopped after 1 step — Continue")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeEnabled();
  fireEvent.click(rebuildButton());
  await tick();
  expect(rebuildPosts(requested)).toHaveLength(2);
  cleanup();
  await tick(10_000);
  expect(rebuildPosts(requested)).toHaveLength(2);
});

it("retries busy refreshes at 1, 2 and 4 s, spends six retries, then pauses without an error", async () => {
  vi.useFakeTimers();
  const { requested } = setup(
    (url, method) => (method === "POST" ? BUSY : url.pathname === PR ? NOT_BUILT : emptyStats),
    LEVEL_EDIT,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(rebuildPosts(requested)).toHaveLength(1);
  await [1_000, 2_000, 4_000, 4_000, 4_000, 4_000].reduce(async (previous, delay, index) => {
    await previous;
    await tick(delay - 1);
    expect(rebuildPosts(requested)).toHaveLength(index + 1);
    await tick(1);
    expect(rebuildPosts(requested)).toHaveLength(index + 2);
  }, Promise.resolve());
  await tick();
  expect(rebuildPosts(requested)).toHaveLength(7);
  expect(screen.getByText("Paused after 0 steps — Continue")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeEnabled();
  expect(screen.queryByText(/Rebuild failed/)).toBeNull();
  await tick(60_000);
  expect(rebuildPosts(requested)).toHaveLength(7);
});

it("honours a longer Retry-After than the schedule before the next refresh", async () => {
  vi.useFakeTimers();
  let posts = 0;
  const { requested } = setup((url, method) => {
    if (method === "POST") {
      posts += 1;
      return posts === 1
        ? [
            429,
            { error: { code: "rate_limited", message: "Try again in 10s" } },
            { "Retry-After": "10" },
          ]
        : FINISHED;
    }
    if (url.pathname !== PR) return emptyStats;
    return posts === 0 ? NOT_BUILT : [200, page([SECOND], "B")];
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick(9_000);
  expect(rebuildPosts(requested)).toHaveLength(1);
  await tick(1_000);
  expect(rebuildPosts(requested)).toHaveLength(2);
  expect(screen.getByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
});

it("a failed step keeps the previous snapshot visible and shows its error", async () => {
  vi.useFakeTimers();
  let posts = 0;
  setup(
    (url, method) => {
      if (method === "POST") {
        posts += 1;
        return posts === 1
          ? stepped(8)
          : [400, { error: { code: "invalid_input", message: "Build step failed" } }];
      }
      return url.pathname === PR ? [200, page([FIRST], "A")] : emptyStats;
    },
    LEVEL_EDIT,
    true,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
  expect(screen.getByText(/Entries below are from the previous snapshot/)).toBeInTheDocument();
  await tick(1_000);
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Rebuild failed: Build step failed. The previous list stays.",
  );
  expect(screen.getByRole("link", { name: /example\/repo #7/ })).toBeInTheDocument();
});

it("a reload or remount starts nothing, even while a build is open", async () => {
  vi.useFakeTimers();
  const building = { ...page([FIRST], "A"), refresh: { ...page().refresh!, building: true } };
  const { client, requested } = setup(
    (url) => (url.pathname === PR ? [200, building] : emptyStats),
    LEVEL_EDIT,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeInTheDocument();
  cleanup();
  render(
    <QueryClientProvider client={client}>
      <FactoryProjectPrMetrics projectId={PROJECT} permissionLevel={LEVEL_EDIT} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick(60_000);
  expect(rebuildPosts(requested)).toEqual([]);
});

it("a Stop leaves the build paused, and a reload reads another Editor's finished build", async () => {
  vi.useFakeTimers();
  let finishedElsewhere = false;
  let started = false;
  const { requested } = setup((url, method) => {
    if (method === "POST") {
      started = true;
      return stepped(4);
    }
    if (url.pathname !== PR) return emptyStats;
    if (finishedElsewhere) return [200, page([SECOND], "B")];
    const current = page([FIRST]);
    return [200, { ...current, refresh: { ...current.refresh!, building: started } }];
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  await tick();
  expect(screen.getByText("Stopped after 1 step — Continue")).toBeInTheDocument();
  finishedElsewhere = true;
  fireEvent.click(screen.getByRole("button", { name: "Reload PR list" }));
  await tick();
  expect(screen.getByRole("link", { name: /example\/repo #8/ })).toBeInTheDocument();
  expect(screen.queryByText(/Building the PR list/)).toBeNull();
  expect(screen.queryByText(/Paused after/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Continue rebuild" })).toBeNull();
  expect(screen.getByRole("button", { name: "Rebuild PR list" })).toBeEnabled();
  expect(rebuildPosts(requested)).toHaveLength(1);
});

it("closing the dialog pauses the loop, and reopening waits for Continue", async () => {
  vi.useFakeTimers();
  const { requested } = setup(
    (url, method) =>
      method === "POST" ? stepped(4) : url.pathname === PR ? BUILDING_WITHOUT_SNAPSHOT : emptyStats,
    LEVEL_EDIT,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(screen.getByRole("dialog")).toBeVisible();
  expect(screen.getByRole("button", { name: "Rebuilding…" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  await tick(10_000);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(rebuildPosts(requested)).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick(10_000);
  expect(screen.getByRole("dialog")).toBeVisible();
  expect(screen.getByText("Stopped after 1 step — Continue")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeEnabled();
  expect(rebuildPosts(requested)).toHaveLength(1);
  fireEvent.click(rebuildButton());
  await tick();
  expect(rebuildPosts(requested)).toHaveLength(2);
});

it("a Retry-After that would pass the ninety-second budget pauses without sending", async () => {
  vi.useFakeTimers();
  const { requested } = setup(
    (url, method) =>
      method === "POST"
        ? [
            429,
            { error: { code: "rate_limited", message: "Try again in 120s" } },
            { "Retry-After": "120" },
          ]
        : url.pathname === PR
          ? NOT_BUILT
          : emptyStats,
    LEVEL_EDIT,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(screen.getByText("Paused after 0 steps — Continue")).toBeInTheDocument();
  await tick(200_000);
  expect(rebuildPosts(requested)).toHaveLength(1);
});

it("a failed first step is a failure, not a build in progress, and keeps no previous list", async () => {
  vi.useFakeTimers();
  setup((url, method) => {
    if (method === "POST")
      return [400, { error: { code: "invalid_input", message: "Build step failed" } }];
    return url.pathname === PR ? NOT_BUILT : emptyStats;
  }, LEVEL_EDIT);
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Rebuild PR list" }));
  await tick();
  expect(screen.getByRole("alert")).toHaveTextContent("Rebuild failed: Build step failed.");
  expect(screen.getByRole("alert")).not.toHaveTextContent("previous list stays");
  expect(screen.queryByText(/Building the PR list/)).toBeNull();
  expect(screen.getByRole("button", { name: "Rebuild PR list" })).toBeEnabled();
});

it("a completed list read from before the click does not end a pause whose refresh is pending", async () => {
  vi.useFakeTimers();
  setup(
    (url, method) => {
      if (method === "POST") return stepped(4);
      if (url.pathname !== PR) return emptyStats;
      return new Promise<Reply>(() => {
        // Never settles: the cached finished read must not count as news.
      });
    },
    LEVEL_EDIT,
    true,
  );
  fireEvent.click(screen.getByRole("button", { name: "PR metrics · Beta" }));
  await tick();
  fireEvent.click(screen.getByRole("button", { name: "Rebuild PR list" }));
  await tick(500);
  fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  await tick();
  expect(screen.getByText("Stopped after 1 step — Continue")).toBeInTheDocument();
});

it.each([
  [401, STATS, "pending"],
  [403, PR, "gap"],
  [404, STATS, "backoff"],
] as const)(
  "a %i refusal from %s aborts an embedded rebuild during %s",
  async (status, source, phase) => {
    vi.useFakeTimers();
    let refused = false;
    let rebuildSignal: AbortSignal | null | undefined;
    let finishStep: (reply: Reply) => void = () => {};
    const pendingStep = new Promise<Reply>((resolve) => {
      finishStep = resolve;
    });
    const { client, requested } = setup(
      (url, method, signal) => {
        if (method === "POST") {
          rebuildSignal = signal;
          return phase === "pending" ? pendingStep : phase === "backoff" ? BUSY : stepped(4);
        }
        if (refused && url.pathname === source)
          return [status, { error: { code: "forbidden", message: "Unavailable" } }];
        return url.pathname === PR ? BUILDING_WITHOUT_SNAPSHOT : emptyStats;
      },
      LEVEL_EDIT,
      false,
      { embedded: true },
    );
    await tick();
    fireEvent.click(rebuildButton());
    await tick();
    expect(rebuildPosts(requested)).toHaveLength(1);
    expect(rebuildSignal?.aborted).toBe(false);
    const requestsBeforeRefusal = requested.length;
    refused = true;
    await act(async () => {
      await client.invalidateQueries({
        queryKey: source === PR ? factoryKeys.mergedPrs(PROJECT) : factoryKeys.lineStats(PROJECT),
        exact: true,
      });
    });
    await tick();
    expect(screen.getByText(/Pull requests are unavailable/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
    expect(rebuildSignal?.aborted).toBe(true);
    await act(async () => finishStep(stepped(8)));
    await tick(100_000);
    expect(rebuildPosts(requested)).toHaveLength(1);
    expect(requested).toHaveLength(requestsBeforeRefusal + 1);
    expect(screen.getByText(/Pull requests are unavailable/)).toBeInTheDocument();
  },
);

it("deactivating the embedded section aborts a pending step and reactivation waits for Continue", async () => {
  vi.useFakeTimers();
  let rebuildSignal: AbortSignal | null | undefined;
  let finishStep: (reply: Reply) => void = () => {};
  const pendingStep = new Promise<Reply>((resolve) => {
    finishStep = resolve;
  });
  const { client, requested, rerender } = setup(
    (url, method, signal) => {
      if (method === "POST") {
        rebuildSignal = signal;
        return pendingStep;
      }
      return url.pathname === PR ? BUILDING_WITHOUT_SNAPSHOT : emptyStats;
    },
    LEVEL_EDIT,
    false,
    { embedded: true },
  );
  await tick();
  fireEvent.click(rebuildButton());
  await tick();
  expect(rebuildSignal?.aborted).toBe(false);
  rerender(
    <QueryClientProvider client={client}>
      <FactoryProjectPrMetrics
        projectId={PROJECT}
        permissionLevel={LEVEL_EDIT}
        embedded
        active={false}
      />
    </QueryClientProvider>,
  );
  await tick();
  expect(rebuildSignal?.aborted).toBe(true);
  await act(async () => finishStep(stepped(8)));
  await tick(10_000);
  expect(rebuildPosts(requested)).toHaveLength(1);
  rerender(
    <QueryClientProvider client={client}>
      <FactoryProjectPrMetrics projectId={PROJECT} permissionLevel={LEVEL_EDIT} embedded active />
    </QueryClientProvider>,
  );
  await tick(10_000);
  expect(screen.getByText("Stopped after 0 steps — Continue")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Continue rebuild" })).toBeEnabled();
  expect(rebuildPosts(requested)).toHaveLength(1);
  fireEvent.click(rebuildButton());
  await tick();
  expect(rebuildPosts(requested)).toHaveLength(2);
});
