import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SystemMessageView } from "./SystemMessage";

// formatMessageTimestamp renders in the viewer's local zone and the runtime's
// locale; pin the locale so the asserted clock doesn't depend on the machine
// running the tests.
beforeEach(() => {
  const { toLocaleTimeString, toLocaleDateString } = Date.prototype;
  vi.spyOn(Date.prototype, "toLocaleTimeString").mockImplementation(function (
    this: Date,
    _locales?: Intl.LocalesArgument,
    options?: Intl.DateTimeFormatOptions,
  ) {
    return toLocaleTimeString.call(this, "en-US", options);
  });
  vi.spyOn(Date.prototype, "toLocaleDateString").mockImplementation(function (
    this: Date,
    _locales?: Intl.LocalesArgument,
    options?: Intl.DateTimeFormatOptions,
  ) {
    return toLocaleDateString.call(this, "en-US", options);
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

// An instant this same local day, so the label renders just the clock time.
const nowEpochSeconds = () => Math.floor(new Date().getTime() / 1000);

function clockAt(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleTimeString("en-US", {
    hour: "numeric",
    minute: "2-digit",
  });
}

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
    const at = nowEpochSeconds();
    render(
      <SystemMessageView
        message={{
          kind: "reminder",
          label: "Reminder",
          body: "Check whether CI passed and report back.",
          reminderAt: at,
          reminderTitle: "Check CI on PR #123",
        }}
      />,
    );

    const row = screen.getByTestId("system-message");
    expect(row).toHaveAttribute("data-system-kind", "reminder");
    expect(row.textContent).toBe(`Reminder · Check CI on PR #123 · ${clockAt(at)}`);
    // The body is collapsed until the row is clicked.
    expect(screen.queryByText(/Check whether CI passed/)).toBeNull();
    fireEvent.click(screen.getByRole("button"));
    expect(screen.getByText(/Check whether CI passed/)).toBeVisible();
  });

  it("renders a legacy untitled reminder with just the local fire time", () => {
    const at = nowEpochSeconds();
    render(
      <SystemMessageView
        message={{
          kind: "reminder",
          label: "Reminder",
          body: "Check whether CI passed.",
          reminderAt: at,
        }}
      />,
    );

    const row = screen.getByTestId("system-message");
    expect(row.textContent).toBe(`Reminder · ${clockAt(at)}`);
    expect(screen.queryByText(/Check whether CI passed/)).toBeNull();
  });
});
