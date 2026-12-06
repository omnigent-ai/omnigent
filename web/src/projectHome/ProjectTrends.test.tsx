import { describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { projectStatusTrendsKey, type ProjectStatusTrends } from "@/lib/projectTrendsApi";
import { ProjectTrends, trendCharts } from "./ProjectTrends";

function trends(overrides: Partial<ProjectStatusTrends["days"][number]> = {}): ProjectStatusTrends {
  return {
    object: "project.status_trends",
    project_id: "project",
    window: "7d",
    today_utc: "2026-03-10",
    bucket: "day",
    days: [
      {
        day_utc: "2026-03-10",
        tickets_filed: 2,
        tickets_finished: 1,
        open_tickets: 4,
        changes_landed: null,
        prs_merged: 0,
        spend_usd: 1.5,
        ...overrides,
      },
    ],
  };
}

describe("trendCharts", () => {
  it("highlights a focused point and clears its guide and tooltip on blur", () => {
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
    client.setQueryData(projectStatusTrendsKey("project", "7d"), trends());
    render(
      <QueryClientProvider client={client}>
        <ProjectTrends projectId="project" statusWindow="7d" onDrill={vi.fn()} />
      </QueryClientProvider>,
    );
    const point = screen.getByRole("img", { name: "Mar 10, 2026: 2" });
    fireEvent.focus(point);
    expect(screen.getByRole("tooltip").textContent).toContain("Tickets filed: 2");
    expect(screen.getByRole("tooltip").textContent).toContain("still in progress");
    expect(screen.getByTestId("project-trend-guide")).toBeTruthy();
    fireEvent.blur(point);
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(screen.queryByTestId("project-trend-guide")).toBeNull();
    cleanup();
    client.clear();
  });

  it("makes each chart one Tab stop, with arrow keys, Home and End between its points", () => {
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
    const base = trends().days[0];
    client.setQueryData(projectStatusTrendsKey("project", "7d"), {
      ...trends(),
      days: [
        { ...base, day_utc: "2026-03-07", tickets_filed: 4 },
        { ...base, day_utc: "2026-03-08", tickets_filed: null },
        { ...base, day_utc: "2026-03-09", tickets_filed: 3 },
        { ...base, day_utc: "2026-03-10", tickets_filed: 1 },
      ],
    });
    render(
      <QueryClientProvider client={client}>
        <ProjectTrends projectId="project" statusWindow="7d" onDrill={vi.fn()} />
      </QueryClientProvider>,
    );
    const charts = screen.getAllByTestId("project-trend-line");
    for (const chart of charts) expect(chart.querySelectorAll("[tabindex='0']")).toHaveLength(1);
    const filed = screen.getByRole("group", { name: "Tickets filed per day" });
    const point = (name: string) => within(filed).getByRole("img", { name });
    act(() => point("Mar 7, 2026: 4").focus());
    // The day without data has no point, so the arrow skips it.
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    expect(document.activeElement).toBe(point("Mar 9, 2026: 3"));
    expect(screen.getByRole("tooltip").textContent).toContain("Tickets filed: 3");
    fireEvent.keyDown(document.activeElement!, { key: "End" });
    expect(document.activeElement).toBe(point("Mar 10, 2026: 1"));
    expect(screen.getByRole("tooltip").textContent).toContain("still in progress");
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    expect(document.activeElement).toBe(point("Mar 10, 2026: 1"));
    fireEvent.keyDown(document.activeElement!, { key: "Home" });
    expect(document.activeElement).toBe(point("Mar 7, 2026: 4"));
    fireEvent.keyDown(document.activeElement!, { key: "ArrowRight" });
    // Tab comes back to the point focused last.
    expect(filed.querySelector("[tabindex='0']")).toBe(point("Mar 9, 2026: 3"));
    cleanup();
    client.clear();
  });

  it("charts changes landed instead of PRs once the project lands commits", () => {
    expect(trendCharts(trends()).map((chart) => chart.title)).toEqual([
      "Tickets filed",
      "Tickets shipped",
      "Open tickets",
      "PRs merged",
      "Spend",
    ]);
    expect(trendCharts(trends({ changes_landed: 3 })).map((chart) => chart.field)).toContain(
      "changes_landed",
    );
  });

  it("drops a chart whose source isn't on this server", () => {
    const titles = trendCharts(trends({ spend_usd: null, prs_merged: null })).map(
      (chart) => chart.title,
    );
    expect(titles).toEqual(["Tickets filed", "Tickets shipped", "Open tickets"]);
  });
});
