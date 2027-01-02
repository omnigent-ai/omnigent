// Guards the shared title-bar slot: only the visible panel contributes header controls.
import { cleanup, render, screen } from "@testing-library/react";
import { useState } from "react";
import { createPortal } from "react-dom";
import { afterEach, expect, it, vi } from "vitest";

import {
  useWorkspacePanelHeader,
  WorkspacePanelHeaderContext,
  WorkspacePanelHeaderSlot,
} from "./WorkspacePanelHeader";

afterEach(cleanup);

function PanelActions() {
  const host = useWorkspacePanelHeader();
  return host ? createPortal(<button type="button">Panel action</button>, host) : null;
}

it("reveals a portaled panel action when focus moves beyond either viewport edge", () => {
  function Header() {
    const [host, setHost] = useState<HTMLDivElement | null>(null);
    return (
      <>
        <WorkspacePanelHeaderSlot hostRef={setHost} />
        <WorkspacePanelHeaderContext.Provider value={host}>
          <PanelActions />
        </WorkspacePanelHeaderContext.Provider>
      </>
    );
  }
  render(<Header />);
  const action = screen.getByRole("button", { name: "Panel action" });
  const viewport = action.parentElement!.parentElement!;
  Object.defineProperties(viewport, {
    scrollWidth: { value: 300 },
    clientWidth: { value: 100 },
  });
  vi.spyOn(viewport, "getBoundingClientRect").mockReturnValue({ left: 20, right: 120 } as DOMRect);
  const actionBounds = vi.spyOn(action, "getBoundingClientRect");
  actionBounds.mockReturnValue({ left: 130, right: 160 } as DOMRect);
  action.focus();
  expect(viewport.scrollLeft).toBe(40);
  action.blur();
  actionBounds.mockReturnValue({ left: 0, right: 30 } as DOMRect);
  action.focus();
  expect(viewport.scrollLeft).toBe(20);
});
