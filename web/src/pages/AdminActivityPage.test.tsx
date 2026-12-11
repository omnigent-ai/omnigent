import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as AdminActivityApi from "@/lib/adminActivityApi";
import { type ActivePeople, getActivePeople } from "@/lib/adminActivityApi";
import { AdminActivityPage } from "./AdminActivityPage";

const mocks = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => mocks.isAdmin }));
vi.mock("@/lib/adminActivityApi", async (importOriginal) => ({
  ...(await importOriginal<typeof AdminActivityApi>()),
  getActivePeople: vi.fn(),
}));

const day = (day_utc: string, opened_app: number, active: number, extra = {}) => ({
  day_utc,
  weekend: false,
  today: false,
  opened_app,
  active,
  slack_senders: 0,
  ...extra,
});

// Counting began partway through Wednesday, so the average starts on Thursday.
const PEOPLE: ActivePeople = {
  object: "app.active_people",
  today_utc: "2026-12-14",
  since_day_utc: "2026-12-09",
  measured_since: Date.UTC(2026, 11, 9, 15) / 1000,
  days: [
    day("2026-12-09", 1, 1),
    day("2026-12-10", 6, 4),
    day("2026-12-11", 4, 2, { slack_senders: 3 }),
    day("2026-12-12", 1, 0, { weekend: true }),
    day("2026-12-13", 0, 0, { weekend: true }),
    day("2026-12-14", 2, 1, { today: true }),
  ],
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AdminActivityPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.isAdmin = true;
  vi.mocked(getActivePeople).mockResolvedValue(PEOPLE);
});
afterEach(cleanup);

describe("AdminActivityPage", () => {
  it("shows each day's counts, newest first, with the average over full weekdays only", async () => {
    renderPage();
    expect(
      await screen.findByText(
        "Weekday average since 2026-12-09: 5 opened the app, 3 did something.",
      ),
    ).toBeInTheDocument();
    const rows = screen.getAllByTestId("admin-active-people-day");
    expect(rows).toHaveLength(6);
    expect(within(rows[0]).getByText("Mon 2026-12-14 (today so far)")).toBeInTheDocument();
    expect(rows[3].textContent).toBe("Fri 2026-12-11423");
    expect(rows[1].className).toContain("text-muted-foreground");
    expect(getActivePeople).toHaveBeenCalledWith(30, expect.anything());
  });

  it("asks nothing of the server for someone who isn't an admin", () => {
    mocks.isAdmin = false;
    renderPage();
    expect(screen.getByText("Only server admins can see active people.")).toBeInTheDocument();
    expect(getActivePeople).not.toHaveBeenCalled();
  });
});
