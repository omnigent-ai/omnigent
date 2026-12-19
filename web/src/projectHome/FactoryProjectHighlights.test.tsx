// Summary journeys guard source limits, UTC windows and refusal after cached private values.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { chooseSummaryWindow } from "@/test/summaryWindow";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { factoryKeys, getFactorySpend } from "@/lib/factoryApi";
import type { ReactNode } from "react";
import { LEVEL_READ, LEVEL_EDIT } from "@/lib/permissionsApi";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FactoryProjectSummary } from "./FactoryProjectSummary";
import { FactoryProjectHighlights } from "./FactoryProjectHighlights";

const projectId = "0123456789abcdef0123456789abcdef";
const lastDay = 20_430;

function serve(override?: (url: URL, method: string) => Response | undefined) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const custom = override?.(url, init?.method ?? "GET");
      if (custom) return custom;
      const days = Number(url.searchParams.get("days")) || 7;
      const end = url.pathname.endsWith("/values") ? lastDay - 1 : lastDay;
      const range = { first_day: end - days + 1, last_day: end };
      const counts = { "ticket.filed": days === 30 ? 9 : 3, "session.started": 2 };
      const body = url.pathname.endsWith("/spend")
        ? {
            ...range,
            unit: "micro_usd",
            total_micros: days === 30 ? 45_670_000 : 12_340_000,
            by_day: [{ day: lastDay, micros: days === 30 ? 45_670_000 : 12_340_000 }],
            approximate: true,
            approximation_reasons: ["unreadable_totals", "delayed_collection"],
          }
        : url.pathname.endsWith("/telemetry")
          ? {
              ...range,
              counts,
              by_day: [{ day: lastDay, counts }],
              approximate: true,
              reasons: ["lossy_collection", "scan_limit"],
            }
          : {
              ...range,
              kpis: [],
              approximate: false,
              partial: false,
              approximation_reasons: [],
              skipped: 0,
              skipped_by_source: {},
            };
      return new Response(JSON.stringify(body), { status: 200 });
    }),
  );
}

function wrap(client: QueryClient, children: ReactNode, entry = "/projects/example?tab=summary") {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <TooltipProvider>{children}</TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("opens supported Highlights without inventing prototype totals", async () => {
  // Collected events and approximate money must not become completed-work or people totals.
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(summaryView(client, LEVEL_READ, true, "kpis"));
  fireEvent.click(screen.getByRole("link", { name: "Highlights" }));
  const highlights = screen.getByRole("region", { name: "Highlights" });
  expect(
    await within(within(highlights).getByRole("region", { name: "Recorded spend" })).findByText(
      "$12.34",
    ),
  ).toBeVisible();
  expect(within(highlights).getByText(/Last 7 days, through today/)).toBeVisible();
  expect(within(highlights).getByText(/read limit was reached/i)).toBeVisible();
  expect(within(highlights).getByText(/delayed collection/)).toBeVisible();
  expect(within(highlights).getAllByText("2025-12-02 to 2025-12-08 UTC")).toHaveLength(2);
  expect(within(highlights).getByText(/People.*not available yet/i)).toBeVisible();
  fireEvent.click(within(highlights).getByText("Daily recorded values"));
  const daily = within(highlights).getByRole("table", { name: "Daily recorded values" });
  expect(within(daily).getByRole("cell", { name: "$12.34" })).toBeVisible();
  expect(within(daily).getByRole("cell", { name: "3" })).toBeVisible();
  expect(screen.getAllByRole("combobox")).toHaveLength(1);
  chooseSummaryWindow(screen.getByLabelText("Window"), 30);
  expect(await within(daily).findByRole("cell", { name: "$45.67" })).toBeVisible();
  expect(await within(daily).findByRole("cell", { name: "9" })).toBeVisible();
  expect(within(highlights).getByText(/Last 30 days, through today/)).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "KPIs" }));
  expect(screen.getByLabelText("Window")).toHaveTextContent("Last 30 days");
  expect(screen.getByText(/Last 30 days, through yesterday/)).toBeVisible();
  expect(await screen.findByText("2025-11-08 to 2025-12-07 UTC")).toBeVisible();
  expect(
    vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/kpis/values?days=30")),
  ).toBe(true);
  expect(within(highlights).getAllByText("2025-11-09 to 2025-12-08 UTC")).toHaveLength(2);
  fireEvent.click(screen.getByRole("link", { name: "Highlights" }));
  expect(daily).toBeVisible();
  expect(screen.getByLabelText("Window")).toHaveTextContent("Last 30 days");
});

it("picks the window from its labelled dropdown with the keyboard", async () => {
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(summaryView(client, LEVEL_READ, true, "kpis"));
  fireEvent.click(screen.getByRole("link", { name: "Highlights" }));
  const highlights = screen.getByRole("region", { name: "Highlights" });
  expect(await within(highlights).findByText(/Last 7 days, through today/)).toBeVisible();
  const trigger = screen.getByRole("combobox", { name: "Window" });
  expect(trigger).toHaveTextContent("Last 7 days");

  fireEvent.keyDown(trigger, { key: "Enter" });
  const menu = await screen.findByRole("listbox");
  // Uses popper positioning rather than trigger-aligned positioning.
  expect(menu).toHaveAttribute("data-align-trigger", "false");
  expect(
    within(menu)
      .getAllByRole("option")
      .map((option) => option.textContent),
  ).toEqual(["Last 7 days", "Last 30 days"]);
  fireEvent.keyDown(within(menu).getByRole("option", { name: "Last 30 days" }), { key: "Enter" });

  expect(await within(highlights).findByText(/Last 30 days, through today/)).toBeVisible();
  expect(trigger).toHaveTextContent("Last 30 days");
});

it("keeps one readable source when the other fails without filling missing daily values", async () => {
  // Independent sources can fail or cover different UTC days; neither implies a zero.
  serve();
  const answer = fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) =>
      String(input).includes("/spend") ? new Response("{}", { status: 503 }) : answer(input),
    ),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(wrap(client, <FactoryProjectHighlights projectId={projectId} days={30} active />));
  expect(await screen.findByText(/Spend is not available/)).toBeVisible();
  expect(
    await within(screen.getByRole("region", { name: "Recorded activity" })).findByText(
      "Tickets filed",
    ),
  ).toBeVisible();
  expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Daily recorded values"));
  const daily = screen.getByRole("table", { name: "Daily recorded values" });
  expect(within(daily).getByRole("cell", { name: "Not available" })).toBeVisible();
  expect(within(daily).getByRole("cell", { name: "9" })).toBeVisible();
  // A retried source may straddle midnight; keep each source's actual days.
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const response = await answer(input);
      if (!String(input).includes("/spend")) return response;
      const body = await response.json();
      return new Response(
        JSON.stringify({
          ...body,
          total_micros: 12_340_000,
          last_day: lastDay - 1,
          by_day: [{ day: lastDay - 1, micros: 12_340_000 }],
        }),
      );
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Retry spend" }));
  expect(
    await within(screen.getByRole("region", { name: "Recorded spend" })).findByText("$12.34"),
  ).toBeVisible();
  expect(within(daily).getAllByRole("cell", { name: "Not available" })).toHaveLength(3);
});

const roleId = (n: number) => n.toString(16).padStart(32, "0");
function snapshot(
  generation: string,
  dimension: string,
  ids: string[],
  cursor: string | null = null,
  days = 7,
) {
  return {
    generation: generation.repeat(32),
    first_day: lastDay - days + 1,
    last_day: lastDay,
    as_of: lastDay * 86400 + 0.65,
    building: false,
    total_micros: generation === "a" ? 90_000_000 : 120_000_000,
    unattributed_role_micros: 20_000_000,
    unattributed_ticket_micros: 30_000_000,
    partial: true,
    skipped: 1,
    skipped_by_source: { unreadable_costs: 1 },
    approximate: true,
    approximation_reasons: ["lossy_collection", "daily_activity_or_link_weights"],
    limitations: "Daily totals have no per-turn ticket costs. Missing links remain unattributed.",
    totals_scope: "generation",
    page_skipped: 0,
    items: ids.map((id) => ({
      [dimension === "role" ? "identity_id" : "ticket_id"]: id,
      micros: 1_000_000,
    })),
    next_cursor: cursor,
  };
}
function summaryView(
  client: QueryClient,
  permissionLevel: number,
  active = true,
  section = "spend",
) {
  return wrap(
    client,
    <FactoryProjectSummary
      projectId={projectId}
      permissionLevel={permissionLevel}
      owner={false}
      active={active}
    />,
    `/projects/example?tab=summary&section=${section}&folder=kept`,
  );
}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

it("keeps paged role and ticket allocations within their generation and shared window", async () => {
  // Empty continuation pages and replaced generations must not mix rows or turn loaded rows into totals.
  let replaced = false;
  let builds = 0;
  let denyBuild = false;
  const requests: { method: string; url: URL }[] = [];
  serve((url, method) => {
    requests.push({ url, method });
    if (url.pathname.endsWith("/identities"))
      return json({
        data: [
          { id: roleId(1), name: "Planner", retired: null },
          {
            id: roleId(2),
            name: "Retired role name",
            retired: { retired_at: 1, reason: "retired" },
          },
        ],
        next_cursor: "names-more",
      });
    if (method === "POST") {
      if (denyBuild) return json({ error: { message: "Not allowed" } }, 403);
      builds++;
      return json({
        complete: builds === 2,
        building: builds !== 2,
        generation: "b",
        progress: builds === 2 ? null : { phase: "costs", sources_read: 10 },
      });
    }
    if (!url.pathname.endsWith("/attribution")) return undefined;
    const days = Number(url.searchParams.get("days"));
    const dimension = url.searchParams.get("dimension")!;
    const after = url.searchParams.get("after");
    if (dimension === "ticket")
      return json(
        snapshot(
          builds >= 2 ? "d" : "t",
          dimension,
          builds >= 2 ? [roleId(13)] : [after ? roleId(12) : roleId(11)],
          builds >= 2 || after ? null : "ticket-next",
          days,
        ),
      );
    if (after === "c1") return json(snapshot("a", dimension, [], "c2", days));
    if (after === "c2")
      return json({ ...snapshot("a", dimension, [roleId(2)], "c3", days), page_skipped: 1 });
    if (after === "c3") {
      replaced = true;
      return json({ error: { code: "invalid_input", message: "Cursor changed" } }, 400);
    }
    return json(
      snapshot(
        replaced || days === 30 ? "b" : "a",
        dimension,
        [replaced || days === 30 ? roleId(3) : roleId(1)],
        replaced || days === 30 ? null : "c1",
        days,
      ),
    );
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(summaryView(client, LEVEL_READ, false));
  expect(requests).toHaveLength(0);
  rendered.rerender(summaryView(client, LEVEL_READ));
  const panel = screen.getByRole("region", { name: "Spend breakdown" });
  expect(await within(panel).findByRole("rowheader", { name: "Planner" })).toBeVisible();
  expect(within(panel).getByText("$90.00")).toBeVisible();
  expect(within(panel).getByText(/As of 2025-12-08 00:00:00 UTC/)).toBeVisible();
  expect(within(panel).getByText("$20.00")).toBeVisible();
  expect(within(panel).getByText(/Partial snapshot/)).toBeVisible();
  expect(within(panel).getByText(/unreadable costs \(1\)/)).toBeVisible();
  expect(within(panel).queryByRole("button", { name: "Build spend breakdown" })).toBeNull();
  expect(builds).toBe(0);
  fireEvent.click(within(panel).getByRole("button", { name: "Load more" }));
  await waitFor(() =>
    expect(requests.some(({ url }) => url.searchParams.get("after") === "c1")).toBe(true),
  );
  await waitFor(() =>
    expect(within(panel).getByRole("button", { name: "Load more" })).toBeEnabled(),
  );
  fireEvent.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(await within(panel).findByRole("rowheader", { name: roleId(2) })).toBeVisible();
  expect(within(panel).queryByText("Retired role name")).toBeNull();
  expect(within(panel).getByText(/1 unreadable groups/)).toBeVisible();
  fireEvent.click(within(panel).getByRole("button", { name: "Load more" }));
  const restart = await within(panel).findByRole("button", { name: "Restart from first page" });
  expect(within(panel).queryByRole("rowheader", { name: "Planner" })).toBeNull();
  fireEvent.click(restart);
  expect(await within(panel).findByRole("rowheader", { name: roleId(3) })).toBeVisible();
  expect(within(panel).getByText("$120.00")).toBeVisible();
  expect(requests.filter(({ url }) => url.pathname.endsWith("/identities"))).toHaveLength(1);
  chooseSummaryWindow(screen.getByLabelText("Window"), 30);
  await waitFor(() =>
    expect(
      requests.some(
        ({ url }) =>
          url.searchParams.get("dimension") === "role" && url.searchParams.get("days") === "30",
      ),
    ).toBe(true),
  );
  fireEvent.click(within(panel).getByRole("button", { name: "By ticket" }));
  expect(await within(panel).findByRole("rowheader", { name: roleId(11) })).toBeVisible();
  expect(within(panel).getByText(/does not provide per-turn/)).toBeVisible();
  fireEvent.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(await within(panel).findByRole("rowheader", { name: roleId(12) })).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Highlights" }));
  const reads = requests.length;
  fireEvent.click(screen.getByRole("link", { name: "Spend breakdown" }));
  expect(within(panel).getByRole("rowheader", { name: roleId(12) })).toBeVisible();
  expect(screen.getByLabelText("Window")).toHaveTextContent("Last 30 days");
  expect(requests).toHaveLength(reads);
  rendered.rerender(summaryView(client, LEVEL_EDIT));
  expect(builds).toBe(0);
  fireEvent.click(within(panel).getByRole("button", { name: "Build spend breakdown" }));
  expect(await within(panel).findByRole("button", { name: "Continue building" })).toBeVisible();
  expect(builds).toBe(1);
  fireEvent.click(within(panel).getByRole("button", { name: "Continue building" }));
  expect(await within(panel).findByRole("button", { name: "Build spend breakdown" })).toBeVisible();
  expect(builds).toBe(2);
  expect(await within(panel).findByRole("rowheader", { name: roleId(13) })).toBeVisible();
  expect(within(panel).queryByRole("rowheader", { name: roleId(12) })).toBeNull();
  denyBuild = true;
  fireEvent.click(within(panel).getByRole("button", { name: "Build spend breakdown" }));
  expect(await within(panel).findByText(/Build is not allowed/)).toBeVisible();
  expect(within(panel).getByRole("rowheader", { name: roleId(13) })).toBeVisible();
  chooseSummaryWindow(screen.getByLabelText("Window"), 7);
  expect(await within(panel).findByRole("rowheader", { name: roleId(13) })).toBeVisible();
  expect(builds).toBe(2);
});

// Refusals survive windows/remounts; Highlights also covers a second shared-query observer.
it.each([
  ...[401, 403, 404].flatMap((status) =>
    ["highlights", "spend"].map((section) => ({ status, section, level: LEVEL_READ })),
  ),
  ...[LEVEL_READ, LEVEL_EDIT].map((level) => ({ status: 409, section: "spend", level })),
])("handles $section for level $level / HTTP $status", async ({ level, status, section }) => {
  let refused = status === 409;
  serve((url) => {
    if (url.pathname.endsWith("/identities")) return json({ data: [], next_cursor: null });
    if (!url.pathname.endsWith(section === "spend" ? "/attribution" : "/spend")) return undefined;
    if (refused) return json({ error: { message: "Unavailable" } }, status);
    return section === "spend" ? json(snapshot("a", "role", [roleId(7)])) : undefined;
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (active = true) => summaryView(client, level, active, section);
  const rendered = render(view(false));
  expect(fetch).not.toHaveBeenCalled();
  rendered.rerender(view());
  if (status === 409) {
    expect(await screen.findByText(/Snapshot unavailable. An Editor can build it/)).toBeVisible();
    expect(screen.queryByText("$0.00")).toBeNull();
    expect(screen.queryByRole("button", { name: "Build spend breakdown" }) !== null).toBe(
      level === LEVEL_EDIT,
    );
    const buildDescription =
      "Works out the selected window's spend by role and by ticket. Each click runs one step, so keep clicking Continue building until it finishes. Larger projects take more steps.";
    if (level === LEVEL_EDIT) {
      expect(screen.getByText(buildDescription)).toBeVisible();
      expect(
        screen.getByRole("button", { name: "Build spend breakdown" }),
      ).toHaveAccessibleDescription(buildDescription);
    } else {
      expect(screen.queryByText(buildDescription)).toBeNull();
    }
  } else {
    const money = section === "spend" ? "$90.00" : "$12.34";
    expect((await screen.findAllByText(money))[0]).toBeVisible();
    refused = true;
    // A second real observer fetches outside Highlights' own refusal wrapper.
    const observer = new QueryObserver(client, {
      queryKey: factoryKeys.spend(projectId, 7),
      queryFn: () => getFactorySpend(projectId, 7),
      enabled: false,
      retry: false,
    });
    const unsubscribe = observer.subscribe(() => {});
    await act(async () => {
      if (section === "highlights") await observer.refetch();
      else await client.invalidateQueries({ queryKey: ["factory", projectId, "spend-breakdown"] });
    });
    unsubscribe();
    expect(await screen.findByText(/Reload the page to check access again/)).toBeVisible();
    expect(screen.queryAllByText(money)).toHaveLength(0);
    const reads = vi.mocked(fetch).mock.calls.length;
    chooseSummaryWindow(screen.getByLabelText("Window"), 30);
    rendered.unmount();
    render(view());
    expect(screen.getByText(/Reload the page to check access again/)).toBeVisible();
    expect(vi.mocked(fetch).mock.calls).toHaveLength(reads);
  }
  expect(vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(0);
});
