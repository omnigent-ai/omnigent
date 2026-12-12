import { createRef } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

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
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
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

describe("DialogOverlay", () => {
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

  it("stays mounted through its fade-out after the dialog closes", () => {
    // jsdom runs no CSS animations, so the closed overlay reports a fade-out name
    // and Radix Presence waits for its animationend before unmounting it.
    const nativeGetComputedStyle = window.getComputedStyle.bind(window);
    vi.stubGlobal("CSS", { escape: (value: string) => value });
    vi.spyOn(window, "getComputedStyle").mockImplementation((element, pseudo) => {
      if (!(element instanceof HTMLElement) || element.dataset.slot !== "dialog-overlay") {
        return nativeGetComputedStyle(element, pseudo);
      }
      return {
        get animationName() {
          return element.dataset.state === "closed" ? "fade-out" : "fade-in";
        },
      } as unknown as CSSStyleDeclaration;
    });
    const dialog = (open: boolean) => (
      <Dialog open={open} onOpenChange={() => {}}>
        <DialogContent>
          <DialogTitle>Test</DialogTitle>
        </DialogContent>
      </Dialog>
    );
    const { rerender } = render(dialog(true));
    const overlay = document.querySelector<HTMLElement>('[data-slot="dialog-overlay"]');
    if (!overlay) throw new Error("dialog overlay did not render");

    rerender(dialog(false));
    expect(overlay).toBeInTheDocument();

    const animationEnd = new Event("animationend");
    Object.defineProperty(animationEnd, "animationName", { value: "fade-out" });
    fireEvent(overlay, animationEnd);
    expect(overlay).not.toBeInTheDocument();
  });
});
