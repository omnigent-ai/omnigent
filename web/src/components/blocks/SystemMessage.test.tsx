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

  it("renders system_reminder collapsed by default and expands on click", () => {
    render(
      <SystemMessageView
        message={{
          kind: "system_reminder",
          label: "System reminder",
          body: "File updated on disk.",
        }}
      />,
    );

    const row = screen.getByTestId("system-message");
    expect(row).toHaveAttribute("data-system-kind", "system_reminder");
    expect(screen.queryByText("File updated on disk.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /System reminder/i }));
    expect(screen.getByText("File updated on disk.")).toBeVisible();
  });

  it("renders a single tool_loaded notice without an expand button", () => {
    render(
      <SystemMessageView
        message={{
          kind: "tool_loaded",
          label: "Tool loaded",
          body: "",
        }}
      />,
    );

    expect(screen.getByTestId("system-message")).toHaveAttribute("data-system-kind", "tool_loaded");
    expect(screen.queryByRole("button")).toBeNull();
  });
});
