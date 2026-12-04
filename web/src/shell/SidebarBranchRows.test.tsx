import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import type { ProjectIdentityBranch } from "@/lib/projectsApi";

import { SidebarBranchRows, branchName, branchSessionIds } from "./SidebarBranchRows";

afterEach(cleanup);

const branch = (number: number, title: string | null = null): ProjectIdentityBranch => ({
  session_id: `b${number}`,
  number,
  title,
  last_activity_at: 1,
});

function renderRows(branches: ProjectIdentityBranch[], activeConversationId?: string) {
  render(
    <MemoryRouter>
      <ul>
        <SidebarBranchRows
          role="Lead"
          branches={branches}
          activeConversationId={activeConversationId}
        />
      </ul>
    </MemoryRouter>,
  );
}

describe("a role's branches in the sidebar", () => {
  it("names each branch by role and two-digit number, with its title beside it", () => {
    expect(branchName("Lead", 2)).toBe("Lead · 02");
    renderRows([branch(1, "venue search"), branch(2)]);
    const rows = screen.getAllByTestId("sidebar-branch-row");
    expect(rows.map((row) => row.textContent)).toEqual(["Lead · 01venue search", "Lead · 02"]);
    expect(rows[0]).toHaveAttribute("title", "Lead · 01 — venue search");
    expect(rows[0]).toHaveAttribute("href", "/c/b1");
  });

  it("highlights the open branch like any open session row", () => {
    renderRows([branch(1), branch(2)], "b2");
    const [first, second] = screen.getAllByTestId("sidebar-branch-row");
    expect(second).toHaveAttribute("aria-current", "page");
    expect(second.className).toContain("bg-[var(--sidebar-active)]");
    expect(first).not.toHaveAttribute("aria-current");
  });

  it("marks a branch whose working state awaits the role's decision", () => {
    renderRows([{ ...branch(1, "catering"), merging: true }, branch(2)]);
    expect(screen.getAllByTestId("sidebar-branch-merging")).toHaveLength(1);
  });

  it("shows three, then folds the rest into +N more", () => {
    renderRows([branch(1), branch(2), branch(3), branch(4), branch(5)]);
    expect(screen.getAllByTestId("sidebar-branch-row")).toHaveLength(3);
    fireEvent.click(screen.getByTestId("sidebar-branch-more"));
    expect(screen.getAllByTestId("sidebar-branch-row")).toHaveLength(5);
    expect(screen.queryByTestId("sidebar-branch-more")).toBeNull();
  });

  it("collects every listed branch's session, so the folder lists none twice", () => {
    const listed = new Map([
      ["lead", { branches: [branch(1), branch(2)] }],
      ["pm", { branches: [branch(3)] }],
    ]);
    expect(branchSessionIds(listed)).toEqual(new Set(["b1", "b2", "b3"]));
  });
});
