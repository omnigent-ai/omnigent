import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NeedsYouList } from "./NeedsYouPanel";
import type { NeedsYouItem } from "./ottoApi";
import type * as OttoApiModule from "./ottoApi";
import { listNeedsYou, setNeedsYouDismissed } from "./ottoApi";
import { renderWithOtto } from "./testUtils";

vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  listNeedsYou: vi.fn(),
  setNeedsYouDismissed: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: vi.fn() }));

function needsYouItem(id: string, title: string): NeedsYouItem {
  return {
    id,
    kind: "decision",
    title,
    where: "web-app · Pick a branch",
    waitingSinceMs: 1_000,
    why: null,
    href: "/projects/p1?ticket=t1",
    refs: { ticketId: "t1", sessionId: null, elicitationId: null },
  };
}

const ask = needsYouItem("decision:p1:t1:4", "Answer the question on Pick a branch");
const other = needsYouItem("decision:p1:t2:9", "Review the sign-off on Ship the export");

/** The server's side: which items are dismissed, as the list reads them back. */
let dismissedIds: Set<string>;

beforeEach(() => {
  dismissedIds = new Set();
  vi.mocked(toast).mockReset();
  vi.mocked(listNeedsYou).mockImplementation(async () => {
    const all = [ask, other];
    return {
      items: all.filter((item) => !dismissedIds.has(item.id)),
      hasMore: false,
      dismissed: all.filter((item) => dismissedIds.has(item.id)),
    };
  });
  vi.mocked(setNeedsYouDismissed).mockImplementation(async (id, dismissed) => {
    if (dismissed) dismissedIds.add(id);
    else dismissedIds.delete(id);
  });
});
afterEach(cleanup);

const rowTitles = () =>
  screen
    .queryAllByTestId("needs-you-item")
    .map((row) => row.querySelector("span[id]")?.textContent);

describe("Dismissing a Needs-you item", () => {
  it("hides it with ×, offers Undo, and keeps it under Show dismissed", async () => {
    const user = userEvent.setup();
    renderWithOtto(<NeedsYouList nowMs={2_000} />);
    const row = (await screen.findByText(ask.title)).closest("li");
    expect(row).not.toBeNull();

    await user.click(within(row as HTMLElement).getByRole("button", { name: "Dismiss" }));

    await waitFor(() => expect(rowTitles()).toEqual([other.title]));
    expect(setNeedsYouDismissed).toHaveBeenCalledWith(ask.id, true);
    await waitFor(() => expect(toast).toHaveBeenCalled());
    const [message, options] = vi.mocked(toast).mock.calls[0];
    expect(message).toBe("Dismissed");
    expect(options).toMatchObject({ description: ask.title, action: { label: "Undo" } });

    // "Show dismissed (n)" lists it, and Bring back returns it to the list.
    await user.click(await screen.findByRole("button", { name: "Show dismissed (1)" }));
    const dismissed = screen.getByRole("list", { name: "Dismissed" });
    expect(within(dismissed).getByText(ask.title)).toBeInTheDocument();
    await user.click(within(dismissed).getByRole("button", { name: "Bring back" }));

    await waitFor(() => expect(rowTitles()).toEqual([ask.title, other.title]));
    expect(setNeedsYouDismissed).toHaveBeenLastCalledWith(ask.id, false);
    expect(screen.queryByRole("button", { name: /dismissed/ })).toBeNull();
  });

  it("brings an item back from the toast's Undo", async () => {
    const user = userEvent.setup();
    renderWithOtto(<NeedsYouList nowMs={2_000} />);
    const row = (await screen.findByText(other.title)).closest("li") as HTMLElement;

    await user.click(within(row).getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(toast).toHaveBeenCalled());
    const action = vi.mocked(toast).mock.calls[0][1]?.action;
    if (!action || typeof action !== "object" || !("onClick" in action)) {
      throw new Error("The toast has no Undo action");
    }
    action.onClick({} as Parameters<typeof action.onClick>[0]);

    await waitFor(() => expect(rowTitles()).toEqual([ask.title, other.title]));
    expect(setNeedsYouDismissed).toHaveBeenLastCalledWith(other.id, false);
  });

  it("keeps the item when the server refuses, and says so", async () => {
    vi.mocked(setNeedsYouDismissed).mockRejectedValueOnce(new Error("offline"));
    const user = userEvent.setup();
    renderWithOtto(<NeedsYouList nowMs={2_000} />);
    const row = (await screen.findByText(ask.title)).closest("li") as HTMLElement;

    await user.click(within(row).getByRole("button", { name: "Dismiss" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't change that. Try again.");
    expect(rowTitles()).toEqual([ask.title, other.title]);
    expect(toast).not.toHaveBeenCalled();
  });
});
