import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ProjectHomeTabs } from "./ProjectSummary";

afterEach(cleanup);

describe("ProjectHomeTabs", () => {
  it("flags mandate proposals waiting on the viewer on the Rules tab", () => {
    const { rerender } = render(
      <ProjectHomeTabs view="board" onChange={() => {}} rulesBadge={2} />,
    );
    expect(screen.getByRole("tab", { name: "Rules, 2 proposed mandate changes" })).toBeVisible();
    rerender(<ProjectHomeTabs view="board" onChange={() => {}} />);
    expect(screen.getByRole("tab", { name: "Rules" })).toBeVisible();
    expect(screen.queryByTestId("project-rules-tab-badge")).toBeNull();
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
