import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ProjectHomeTabs } from "./ProjectSummary";

afterEach(cleanup);

describe("ProjectHomeTabs", () => {
  it("shows Rules beside Board and Summary, keeping Files in the sidebar", () => {
    render(<ProjectHomeTabs view="board" onChange={() => {}} />);
    expect(screen.queryByRole("tab", { name: "Files" })).toBeNull();
    expect(screen.getByRole("tab", { name: "Rules" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "Board" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "Summary" })).toBeVisible();
  });

  it("wraps a crowded row instead of scrolling its tools out of reach", () => {
    // WHY: a sideways-scrolling row hid Automations and Files past the right edge.
    render(
      <ProjectHomeTabs
        view="board"
        onChange={() => {}}
        end={<button type="button">Files</button>}
      />,
    );
    const row = screen.getByRole("tablist", { name: "Project views" }).parentElement!;
    expect(row).toHaveClass("flex-wrap");
    expect(row).not.toHaveClass("overflow-x-auto");
    expect(screen.getByRole("button", { name: "Files" })).toBeVisible();
  });
});
