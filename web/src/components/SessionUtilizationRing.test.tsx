import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Session, SessionQueueStats } from "@/lib/types";
import { SessionUtilizationRing, utilizationSummary } from "./SessionUtilizationRing";

vi.mock("@/lib/sessionsApi", () => ({ getSessionSlim: vi.fn(() => new Promise(() => {})) }));

afterEach(cleanup);

const stats = (overrides: Partial<SessionQueueStats>): SessionQueueStats => ({
  busy5mS: 0,
  queuedWhileBusy5mS: 0,
  queuedForS: 0,
  utilizationState: "idle",
  ...overrides,
});

describe("utilizationSummary", () => {
  it("reads the last 10 minutes as a fill and a hover line", () => {
    expect(utilizationSummary(stats({}))).toEqual({
      state: "idle",
      fill: 0,
      label: "Idle: no tasks in the last 10 minutes",
    });
    // Five busy minutes are half the window; ten are all of it.
    expect(utilizationSummary(stats({ busy5mS: 300, utilizationState: "ok" }))).toEqual({
      state: "ok",
      fill: 0.5,
      label: "50% utilized (running tasks for 5 minutes of the last 10)",
    });
    expect(utilizationSummary(stats({ busy5mS: 450, utilizationState: "busy" }))?.label).toBe(
      "75% utilized (running tasks for 8 minutes of the last 10)",
    );
    expect(
      utilizationSummary(stats({ busy5mS: 600, queuedForS: 620, utilizationState: "over" })),
    ).toEqual({
      state: "over",
      fill: 1,
      label:
        "Falling behind: messages have waited 10 minutes without a break. " +
        "100% utilized (running tasks for 10 minutes of the last 10)",
    });
    // Falling behind keeps the real share of time working rather than jumping to 100%.
    expect(
      utilizationSummary(stats({ busy5mS: 30, queuedForS: 700, utilizationState: "over" })),
    ).toEqual({
      state: "over",
      fill: 0.05,
      label:
        "Falling behind: messages have waited 12 minutes without a break. " +
        "5% utilized (running tasks for 1 minute of the last 10)",
    });
    // An older server sends no wait.
    expect(
      utilizationSummary(stats({ busy5mS: 600, queuedForS: null, utilizationState: "over" }))
        ?.label,
    ).toBe("Falling behind. 100% utilized (running tasks for 10 minutes of the last 10)");
    // A few seconds of work still reads as a minute, not "0 minutes".
    expect(utilizationSummary(stats({ busy5mS: 8, utilizationState: "ok" }))?.label).toBe(
      "1% utilized (running tasks for 1 minute of the last 10)",
    );
    expect(utilizationSummary(stats({ utilizationState: null }))).toBeNull();
  });
});

describe("SessionUtilizationRing", () => {
  function renderRing(queueStats: SessionQueueStats | null) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData<Partial<Session>>(["session", "s1"], { queueStats });
    return render(
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <SessionUtilizationRing sessionId="s1" />
        </TooltipProvider>
      </QueryClientProvider>,
    );
  }

  it("shows the agent's state from the chat's own session read, colored by it", () => {
    renderRing(stats({ busy5mS: 600, queuedForS: 660, utilizationState: "over" }));
    const ring = screen.getByTestId("session-utilization");
    expect(ring).toHaveAttribute("data-state", "over");
    expect(ring).toHaveAccessibleName(
      "Falling behind: messages have waited 11 minutes without a break. " +
        "100% utilized (running tasks for 10 minutes of the last 10)",
    );
    expect(ring.querySelector("svg")).toHaveClass("text-destructive");
  });

  it("stays out of the header when the server keeps no record of the session", () => {
    renderRing(null);
    expect(screen.queryByTestId("session-utilization")).toBeNull();
  });
});
