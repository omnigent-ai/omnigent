import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { StatusBucket } from "@/shell/sidebarNav";
import { KanbanLaneTabs } from "./ProjectKanbanBoard";
import { KANBAN_COLUMNS } from "./projectKanban";

afterEach(cleanup);

function renderTabs(counts: Partial<Record<StatusBucket, number>>) {
  render(
    <KanbanLaneTabs
      cardCounts={new Map(KANBAN_COLUMNS.map((column) => [column, counts[column] ?? 0]))}
      renderLane={(column) => <p data-testid="lane">{column}</p>}
    />,
  );
}

describe("KanbanLaneTabs", () => {
  it("fills only the selected lane while keeping the strip transparent", () => {
    renderTabs({ Working: 2 });
    const activeTab = screen.getByRole("tab", { name: /Working/ });
    const inactiveTab = screen.getByRole("tab", { name: /Draft/ });
    const fillClasses = [
      "group-data-[variant=line]/tabs-list:data-active:bg-muted",
      "dark:group-data-[variant=line]/tabs-list:data-active:bg-muted",
    ];
    // The line variant's own transparent fill would outrank the muted one on the active tab.
    const lineVariantClearFills = [
      "group-data-[variant=line]/tabs-list:data-active:bg-transparent",
      "dark:group-data-[variant=line]/tabs-list:data-active:bg-transparent",
    ];
    const selectedShape = ["rounded-md", "-mx-3", "px-3", "border-b-0"];

    expect(activeTab).toHaveClass(...fillClasses, ...selectedShape);
    for (const className of lineVariantClearFills) {
      expect(activeTab).not.toHaveClass(className);
    }
    for (const className of [...fillClasses, ...selectedShape]) {
      expect(inactiveTab).not.toHaveClass(className);
    }
    // Unselected tabs keep main's look, including the bottom border that shows keyboard focus.
    expect(inactiveTab).toHaveClass(
      "px-0",
      "border-b-2",
      "border-transparent",
      "focus-visible:border-foreground",
    );
    expect(within(activeTab).getByText("2")).toHaveClass("bg-background");
    expect(within(inactiveTab).getByText("0")).not.toHaveClass("bg-background");
    expect(screen.getByRole("tablist")).toHaveAttribute("data-variant", "line");
    expect(screen.getByRole("tablist")).toHaveClass("bg-transparent");
    expect(screen.getByRole("tablist")).not.toHaveClass("bg-muted");
    expect(activeTab).toHaveAttribute("aria-selected", "true");
    expect(activeTab).toHaveAttribute("data-state", "active");
    expect(inactiveTab).toHaveAttribute("aria-selected", "false");
  });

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

  it("opens on the first lane when the board is empty", () => {
    renderTabs({});
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("Draft");
  });
});
