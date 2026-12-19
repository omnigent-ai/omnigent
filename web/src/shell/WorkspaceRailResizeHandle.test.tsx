import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WorkspaceRailEdgeHandle } from "./WorkspaceRailResizeHandle";

function handleProps(onPointerDown = vi.fn(), onKeyDown = vi.fn()) {
  return {
    onPointerDown,
    onPointerMove: vi.fn(),
    onPointerUp: vi.fn(),
    onPointerCancel: vi.fn(),
    onLostPointerCapture: vi.fn(),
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
  it("has one separator, inside the rail, for the keyboard and assistive tech", () => {
    renderRail();
    const rail = screen.getByRole("complementary", { name: "Workspace" });
    const separator = screen.getByRole("separator", { name: "Resize panel" });
    expect(rail).toContainElement(separator);
    expect(separator).toHaveAttribute("tabindex", "0");
  });

  it("neither drags nor takes focus while the session is created", () => {
    const props = renderRail({ pending: true });
    const separator = screen.getByRole("separator", { name: "Resize panel" });
    expect(separator).toHaveAttribute("aria-disabled", "true");
    expect(separator).toHaveAttribute("tabindex", "-1");
    fireEvent.pointerDown(separator);
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(props.onPointerDown).not.toHaveBeenCalled();
    expect(props.onKeyDown).not.toHaveBeenCalled();
  });
});
