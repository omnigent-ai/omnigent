// Spend journeys guard pagination, UTC windows and refusal after cached private values.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { chooseSummaryWindow } from "@/test/summaryWindow";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { LEVEL_READ, LEVEL_EDIT } from "@/lib/permissionsApi";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FactoryProjectSummary } from "./FactoryProjectSummary";

const projectId = "0123456789abcdef0123456789abcdef";
const lastDay = 20_430;

function serve(override: (url: URL, method: string) => Response | undefined) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const custom = override(url, init?.method ?? "GET");
      if (custom) return custom;
      const days = Number(url.searchParams.get("days")) || 7;
      const counts = { "ticket.filed": days === 30 ? 9 : 3, "session.started": 2 };
      return json({
        first_day: lastDay - days + 1,
        last_day: lastDay,
        counts,
        by_day: [{ day: lastDay, counts }],
        approximate: true,
        reasons: ["lossy_collection", "scan_limit"],
      });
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
  fireEvent.click(screen.getByRole("link", { name: "Insights" }));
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

// Refusals survive windows and remounts.
it.each([
  ...[401, 403, 404].map((status) => ({ status, section: "spend", level: LEVEL_READ })),
  ...[LEVEL_READ, LEVEL_EDIT].map((level) => ({ status: 409, section: "spend", level })),
])("handles $section for level $level / HTTP $status", async ({ level, status, section }) => {
  let refused = status === 409;
  serve((url) => {
    if (url.pathname.endsWith("/identities")) return json({ data: [], next_cursor: null });
    if (!url.pathname.endsWith("/attribution")) return undefined;
    if (refused) return json({ error: { message: "Unavailable" } }, status);
    return json(snapshot("a", "role", [roleId(7)]));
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
    const money = "$90.00";
    expect((await screen.findAllByText(money))[0]).toBeVisible();
    refused = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", projectId, "spend-breakdown"] });
    });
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
