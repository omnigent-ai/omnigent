import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HoverCard, HoverCardContent, HoverCardTrigger } from "./hover-card";

function renderCard(onOpenChange: (open: boolean) => void) {
  return render(
    <HoverCard open={false} onOpenChange={onOpenChange} openDelay={20} closeDelay={20}>
      <HoverCardTrigger asChild>
        <button type="button">Trigger</button>
      </HoverCardTrigger>
      <HoverCardContent>Summary</HoverCardContent>
    </HoverCard>,
  );
}

/** A click on the trigger: the pointer enters it, then focuses it, so the card opens twice. */
function pointThenFocus(trigger: HTMLElement) {
  fireEvent.pointerEnter(trigger, { pointerType: "mouse" });
  fireEvent.focus(trigger);
}

const elapse = (ms: number) =>
  act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, ms);
    });
  });

afterEach(() => {
  cleanup();
});

describe("HoverCard", () => {
  it("reports opening after its delay while mounted", async () => {
    const onOpenChange = vi.fn();
    renderCard(onOpenChange);
    pointThenFocus(screen.getByRole("button", { name: "Trigger" }));
    await elapse(60);
    expect(onOpenChange).toHaveBeenCalledWith(true);
  });

  it("reports nothing once unmounted, though an open was still pending", async () => {
    const onOpenChange = vi.fn();
    const view = renderCard(onOpenChange);
    pointThenFocus(screen.getByRole("button", { name: "Trigger" }));
    view.unmount();
    await elapse(60);
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});
