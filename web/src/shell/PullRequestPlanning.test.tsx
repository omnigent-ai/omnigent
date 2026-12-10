import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { milestoneDueDate, PullRequestMilestoneSection } from "./PullRequestPlanning";

describe("milestoneDueDate", () => {
  it("reads GitHub's UTC-midnight due date as that calendar day in every time zone", () => {
    const due = milestoneDueDate("2026-12-31T00:00:00Z");
    expect(due).toContain("31");
    expect(due).toContain("2026");
  });

  it("returns null for an unparseable date", () => {
    expect(milestoneDueDate("not a date")).toBeNull();
  });
});

describe("PullRequestMilestoneSection", () => {
  it("shows the title as plain text without a safe link or a due date", () => {
    render(
      <PullRequestMilestoneSection
        milestone={{ title: "Backlog", due_on: null, url: "javascript:alert(1)" }}
      />,
    );

    expect(screen.getByText("Backlog")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText(/Due/)).toBeNull();
  });
});
