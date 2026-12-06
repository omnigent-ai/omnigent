import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";

import { setEmbedRoot } from "@/lib/host";
import { Dialog, DialogContent, DialogTitle } from "./dialog";
import {
  DropdownMenu,
  DropdownMenuAtPoint,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "./dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "./popover";

afterEach(() => {
  cleanup();
  setEmbedRoot(null);
});

// A modal Dialog's scroll lock watches `document` for wheel events and cancels
// the ones it cannot place inside the dialog. Menus and popovers open in a
// portal outside the dialog's content, so a list inside them could not scroll.
function renderInDialog(layer: ReactNode) {
  return render(
    <Dialog open onOpenChange={() => {}}>
      <DialogContent>
        <DialogTitle>New automation</DialogTitle>
        <p data-testid="dialog-body">Body</p>
        {layer}
      </DialogContent>
    </Dialog>,
  );
}

/** True when the browser may still scroll after the wheel event: nothing cancelled it. */
function wheelScrolls(target: HTMLElement): boolean {
  return fireEvent.wheel(target, { deltaY: 120 });
}

describe("wheel inside layers portalled out of a Dialog", () => {
  it("lets a dropdown menu and its sub-menu scroll while the dialog lock cancels the rest", () => {
    renderInDialog(
      <DropdownMenu open modal={false}>
        <DropdownMenuTrigger>Claude Code</DropdownMenuTrigger>
        <DropdownMenuContent>
          <DropdownMenuItem>Codex</DropdownMenuItem>
          <DropdownMenuSub open>
            <DropdownMenuSubTrigger>Edit</DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem>Opus</DropdownMenuItem>
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </DropdownMenuContent>
      </DropdownMenu>,
    );

    expect(wheelScrolls(screen.getByRole("menuitem", { name: "Codex" }))).toBe(true);
    expect(wheelScrolls(screen.getByRole("menuitem", { name: "Opus" }))).toBe(true);
    // The lock is live: a wheel over the dialog's own body is still cancelled here.
    expect(wheelScrolls(screen.getByTestId("dialog-body"))).toBe(false);
  });

  it("lets a popover list scroll", () => {
    renderInDialog(
      <Popover open modal={false}>
        <PopoverTrigger>Every day at 9:00 AM</PopoverTrigger>
        <PopoverContent>
          <p>Hours</p>
        </PopoverContent>
      </Popover>,
    );

    expect(wheelScrolls(screen.getByText("Hours"))).toBe(true);
    expect(wheelScrolls(screen.getByTestId("dialog-body"))).toBe(false);
  });
});

describe("DropdownMenuAtPoint", () => {
  // An embedded app's stylesheet applies only inside its root, so an anchor under the page's
  // body would lose `position: fixed` and open the menu in the window's corner.
  it.each([false, true])(
    "anchors the menu at the point, with the app's other overlays (embedded: %s)",
    (embedded) => {
      const root = document.createElement("div");
      document.body.append(root);
      if (embedded) setEmbedRoot(root);
      render(
        <DropdownMenuAtPoint point={{ x: 120, y: 48 }} onClose={() => {}}>
          <DropdownMenuContent>
            <DropdownMenuItem>Copy path</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenuAtPoint>,
      );
      const anchor = document.querySelector<HTMLElement>("[data-menu-point-anchor]")!;
      expect(anchor.parentElement).toBe(embedded ? root : document.body);
      expect(anchor).toHaveClass("fixed");
      expect(anchor).toHaveStyle({ left: "120px", top: "48px" });
      expect(screen.getByRole("menuitem", { name: "Copy path" })).toBeVisible();
      root.remove();
    },
  );

  it("closes on Escape", () => {
    let closed = 0;
    render(
      <DropdownMenuAtPoint point={{ x: 0, y: 0 }} onClose={() => closed++}>
        <DropdownMenuContent>
          <DropdownMenuItem>Copy path</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenuAtPoint>,
    );
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(closed).toBe(1);
  });
});
