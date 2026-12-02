import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { StatusBucket } from "@/shell/sidebarNav";
import { KanbanLaneTabs } from "./ProjectKanbanBoard";
import { KANBAN_COLUMNS } from "./projectKanban";
import { usePhoneLaneStore } from "./phoneLaneStore";

afterEach(cleanup);
beforeEach(() => usePhoneLaneStore.setState({ lanes: {} }));

function renderTabs(counts: Partial<Record<StatusBucket, number>>, laneKey = "sessions:Shipping") {
  return render(
    <KanbanLaneTabs
      laneKey={laneKey}
      cardCounts={new Map(KANBAN_COLUMNS.map((column) => [column, counts[column] ?? 0]))}
      renderLane={(column) => <p data-testid="lane">{column}</p>}
    />,
  );
}

describe("KanbanLaneTabs", () => {
  it("opens on the first lane with cards and shows one lane at a time", () => {
    renderTabs({ Working: 2, Done: 5 });
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      "Draft0",
      "Needs attention0",
      "Working2",
      "Unread0",
      "Done5",
    ]);
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("Working");
    expect(screen.getByTestId("lane")).toHaveTextContent("Working");

    fireEvent.mouseDown(screen.getByRole("tab", { name: /Done/ }));
    expect(screen.getByTestId("lane")).toHaveTextContent("Done");
    expect(screen.getAllByTestId("lane")).toHaveLength(1);
  });

  it("keeps each project's picked lane when its board comes back", () => {
    const first = renderTabs({ Working: 2, Done: 5 });
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Done/ }));
    // Leaving for a session unmounts the board; coming back mounts a new one.
    first.unmount();
    const again = renderTabs({ Working: 2, Done: 5 });
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("Done");
    again.unmount();
    // Another project opens on its own first lane with cards.
    renderTabs({ Working: 2, Done: 5 }, "sessions:Billing");
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("Working");
  });

  it("opens on the first lane when the board is empty", () => {
    renderTabs({});
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("Draft");
  });
});
