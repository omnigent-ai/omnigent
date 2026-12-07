// Summary journeys guard source limits, UTC windows and refusal after cached private values.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FactoryProjectSummary } from "./FactoryProjectSummary";
import { FactoryProjectHighlights } from "./FactoryProjectHighlights";

const projectId = "0123456789abcdef0123456789abcdef";
const lastDay = 20_430;

function serve() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      const days = Number(url.searchParams.get("days")) || 7;
      const range = { first_day: lastDay - days + 1, last_day: lastDay };
      const body = url.pathname.endsWith("/spend")
        ? {
            ...range,
            unit: "micro_usd",
            total_micros: days === 30 ? 45_670_000 : 12_340_000,
            by_day: [{ day: lastDay, micros: days === 30 ? 45_670_000 : 12_340_000 }],
            approximate: true,
            approximation_reasons: ["unreadable_totals"],
          }
        : url.pathname.endsWith("/telemetry")
          ? {
              ...range,
              counts: { "ticket.filed": days === 30 ? 9 : 3, "session.started": 2 },
              by_day: [
                {
                  day: lastDay,
                  counts: { "ticket.filed": days === 30 ? 9 : 3, "session.started": 2 },
                },
              ],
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

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("opens supported Highlights without inventing prototype totals", async () => {
  // Collected events and approximate money must not become completed-work or people totals.
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/projects/example?tab=summary"]}>
        <TooltipProvider>
          <FactoryProjectSummary projectId={projectId} permissionLevel={10} owner={false} active />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("link", { name: "Highlights" }));
  const highlights = screen.getByRole("region", { name: "Highlights" });
  expect(
    await within(within(highlights).getByRole("region", { name: "Recorded spend" })).findByText(
      "$12.34",
    ),
  ).toBeVisible();
  expect(within(highlights).getByText(/Last 7 days, through today/)).toBeVisible();
  expect(within(highlights).getByText(/read limit was reached/i)).toBeVisible();
  expect(within(highlights).getByText(/People.*not available yet/i)).toBeVisible();
  fireEvent.click(within(highlights).getByText("Daily recorded values"));
  const daily = within(highlights).getByRole("table", { name: "Daily recorded values" });
  expect(within(daily).getByRole("cell", { name: "$12.34" })).toBeVisible();
  expect(within(daily).getByRole("cell", { name: "3" })).toBeVisible();
  expect(screen.getAllByRole("combobox")).toHaveLength(1);
  fireEvent.change(screen.getByLabelText("Window"), { target: { value: "30" } });
  expect(await within(daily).findByRole("cell", { name: "$45.67" })).toBeVisible();
  expect(await within(daily).findByRole("cell", { name: "9" })).toBeVisible();
  expect(within(highlights).getByText(/Last 30 days, through today/)).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "KPIs" }));
  expect(screen.getByLabelText("Window")).toHaveValue("30");
  expect(screen.getByText(/Last 30 days, through yesterday/)).toBeVisible();
  fireEvent.click(screen.getByRole("link", { name: "Highlights" }));
  expect(daily).toBeVisible();
  expect(screen.getByLabelText("Window")).toHaveValue("30");
});

// A refusal must survive window changes and remounts; cached money must never reappear.
it.each([401, 403, 404])(
  "hides cached Highlights and stops reads after HTTP %s",
  async (status) => {
    serve();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    function view(days: number, active = true) {
      return (
        <QueryClientProvider client={client}>
          <FactoryProjectHighlights projectId={projectId} days={days} active={active} />
        </QueryClientProvider>
      );
    }
    const rendered = render(view(7, false));
    expect(fetch).not.toHaveBeenCalled();
    rendered.rerender(view(7));
    expect(
      await within(screen.getByRole("region", { name: "Recorded spend" })).findByText("$12.34"),
    ).toBeVisible();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ error: { code: "forbidden", message: "Not available" } }), {
            status,
          }),
      ),
    );
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", projectId] });
    });
    expect(await screen.findByText(/Reload the page to check access again/)).toBeVisible();
    expect(screen.queryByText("$12.34")).not.toBeInTheDocument();
    const requests = vi.mocked(fetch).mock.calls.length;
    rendered.rerender(view(30));
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", projectId] });
    });
    expect(vi.mocked(fetch).mock.calls).toHaveLength(requests);
    rendered.unmount();
    render(view(7));
    expect(screen.getByText(/Reload the page to check access again/)).toBeVisible();
    expect(screen.queryByText("$12.34")).not.toBeInTheDocument();
  },
);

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
  render(
    <QueryClientProvider client={client}>
      <FactoryProjectHighlights projectId={projectId} days={30} active />
    </QueryClientProvider>,
  );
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
