import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SystemMessageView } from "./SystemMessage";

afterEach(cleanup);

describe("SystemMessageView", () => {
  it.each(["subagent_wake", "session_resumed"] as const)("hides %s control notices", (kind) => {
    const { container } = render(
      <SystemMessageView
        message={{
          kind,
          label: "Sub-agent result ready",
          body: "",
        }}
      />,
    );

    expect(screen.queryByTestId("system-message")).toBeNull();
    expect(container.textContent).toBe("");
  });

  it("renders a titled reminder as a muted row without the System prefix", () => {
    render(
      <SystemMessageView
        message={{
          kind: "reminder",
          label: "Reminder",
          body: "Check whether CI passed and report back.",
          reminderAt: Date.parse("2026-11-12T23:00:00Z") / 1000,
          reminderTitle: "Check CI on PR #123",
        }}
      />,
    );

    const row = screen.getByTestId("system-message");
    expect(row).toHaveAttribute("data-system-kind", "reminder");
    expect(row.textContent).not.toContain("System:");
    expect(row.textContent).toContain("Reminder · Check CI on PR #123");
    // The fire time renders in the viewer's local zone, not the header's UTC.
    expect(row.textContent).toContain(
      new Date(Date.parse("2026-11-12T23:00:00Z")).toLocaleString(undefined, {
        month: "short",
        day: "numeric",
      }),
    );
    // The body is collapsed until the row is clicked.
    expect(screen.queryByText(/Check whether CI passed/)).toBeNull();
    fireEvent.click(screen.getByRole("button"));
    expect(screen.getByText(/Check whether CI passed/)).toBeVisible();
  });

  it("renders a legacy untitled reminder with just the local fire time", () => {
    render(
      <SystemMessageView
        message={{
          kind: "reminder",
          label: "Reminder",
          body: "Check whether CI passed.",
          reminderAt: Date.parse("2026-11-12T23:00:00Z") / 1000,
        }}
      />,
    );

    const row = screen.getByTestId("system-message");
    expect(row.textContent).toContain("Reminder · ");
    expect(row.textContent).not.toContain("PR #123");
  });
});
