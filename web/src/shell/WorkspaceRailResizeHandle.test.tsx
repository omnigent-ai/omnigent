import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WorkspaceRailEdgeHandle } from "./WorkspaceRailResizeHandle";

function handleProps(onMouseDown = vi.fn(), onKeyDown = vi.fn()) {
  return {
    onMouseDown,
    onKeyDown,
    role: "separator" as const,
    "aria-orientation": "vertical" as const,
    "aria-label": "Resize panel",
    "aria-disabled": false,
    tabIndex: 0,
  };
}

/** The rail with its separator. */
function renderRail({ pending = false } = {}) {
  const props = handleProps();
  render(
    <aside aria-label="Workspace">
      <WorkspaceRailEdgeHandle handleProps={props} pending={pending} />
    </aside>,
  );
  return props;
}

afterEach(cleanup);

describe("the workspace rail's resize handle", () => {
  it("has one separator, inside the rail, for the pointer, the keyboard and assistive tech", () => {
    const props = renderRail();
    const rail = screen.getByRole("complementary", { name: "Workspace" });
    const separator = screen.getByRole("separator", { name: "Resize panel" });
    expect(rail).toContainElement(separator);
    expect(separator).toHaveAttribute("tabindex", "0");
    fireEvent.mouseDown(separator);
    expect(props.onMouseDown).toHaveBeenCalledTimes(1);
  });

  it("neither drags nor takes focus while the session is created", () => {
    const props = renderRail({ pending: true });
    const separator = screen.getByRole("separator", { name: "Resize panel" });
    expect(separator).toHaveAttribute("aria-disabled", "true");
    expect(separator).toHaveAttribute("tabindex", "-1");
    fireEvent.mouseDown(separator);
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(props.onMouseDown).not.toHaveBeenCalled();
    expect(props.onKeyDown).not.toHaveBeenCalled();
  });
});
