import { createRef } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { Dialog, DialogContent, DialogOverlay, DialogPortal, DialogTitle } from "./dialog";

// The iOS shell keeps the WKWebView layout viewport full-height when the soft
// keyboard opens, so a modal capped at `85vh` and centered on `50%` would sit
// partly behind the keyboard. DialogContent pins its height cap and centering
// origin to the keyboard-aware `--omnigent-viewport-height` — but only inside
// the iOS shell. These tests pin that gating.

function setIOS(on: boolean): void {
  if (on) {
    (window as unknown as Record<string, unknown>).omnigentNative = { kind: "ios" };
  } else {
    delete (window as unknown as Record<string, unknown>).omnigentNative;
  }
}

afterEach(() => {
  cleanup();
  setIOS(false);
});

function renderDialog() {
  return render(
    <Dialog open onOpenChange={() => {}}>
      <DialogContent>
        <DialogTitle>Test</DialogTitle>
      </DialogContent>
    </Dialog>,
  );
}

describe("DialogContent keyboard-aware sizing", () => {
  it("caps height and centering to the visible viewport inside the iOS shell", () => {
    setIOS(true);
    renderDialog();
    const content = screen.getByRole("dialog");
    // Inline style (not a class) so it wins over any caller's max-h-[85vh].
    expect(content.style.maxHeight).toContain("--omnigent-viewport-height");
    expect(content.style.top).toContain("--omnigent-viewport-height");
  });

  it("applies no viewport inline style off the iOS shell", () => {
    setIOS(false);
    renderDialog();
    const content = screen.getByRole("dialog");
    expect(content.style.maxHeight).toBe("");
    expect(content.style.top).toBe("");
  });
});

describe("DialogContent column sizing", () => {
  it("uses a single zero-minimum column so unbreakable content cannot widen the panel", () => {
    renderDialog();
    expect(screen.getByRole("dialog")).toHaveClass("grid-cols-[minmax(0,1fr)]");
  });
});

describe("DialogOverlay ref forwarding", () => {
  // Radix Presence reads the overlay node through this ref to wait for its exit
  // animation; a plain function component drops the ref on React 18.
  it("attaches a forwarded ref to the overlay element", () => {
    const overlayRef = createRef<HTMLDivElement>();
    render(
      <Dialog open onOpenChange={() => {}}>
        <DialogPortal>
          <DialogOverlay ref={overlayRef} />
        </DialogPortal>
      </Dialog>,
    );

    expect(overlayRef.current).toBeInstanceOf(HTMLDivElement);
    expect(overlayRef.current).toHaveAttribute("data-slot", "dialog-overlay");
  });
});
