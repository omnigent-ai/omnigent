import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect, useState, type ComponentProps } from "react";
import type * as TooltipPrimitiveModule from "radix-ui/tooltip";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Popover, PopoverContent, PopoverTrigger } from "./popover";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "./tooltip";

const portalRenders = vi.hoisted(() => ({ count: 0, mounts: 0 }));
// Passes through to Radix and counts renders and mounts of the content's portal, the work a closed tooltip skips.
vi.mock("radix-ui/tooltip", async (importOriginal) => {
  const actual = await importOriginal<typeof TooltipPrimitiveModule>();
  return {
    ...actual,
    Portal: (props: ComponentProps<typeof actual.Portal>) => {
      portalRenders.count += 1;
      useEffect(() => {
        portalRenders.mounts += 1;
      }, []);
      return <actual.Portal {...props} />;
    },
  };
});

afterEach(() => {
  cleanup();
  portalRenders.count = 0;
  portalRenders.mounts = 0;
});

describe("TooltipTrigger inside a popover trigger", () => {
  it("gets focus back when the popover closes with Escape", async () => {
    render(
      <TooltipProvider>
        <Popover>
          <Tooltip>
            <PopoverTrigger asChild>
              <TooltipTrigger>Checks</TooltipTrigger>
            </PopoverTrigger>
            <TooltipContent>2 failing</TooltipContent>
          </Tooltip>
          <PopoverContent aria-label="Checks list">Jobs</PopoverContent>
        </Popover>
      </TooltipProvider>,
    );
    const trigger = screen.getByRole("button", { name: "Checks" });
    await userEvent.click(trigger);
    expect(await screen.findByRole("dialog", { name: "Checks list" })).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Checks list" })).toBeNull();
    expect(trigger).toHaveFocus();
  });
});

describe("Tooltip content mounting", () => {
  function CopyTooltip(props: ComponentProps<typeof Tooltip>) {
    return (
      <TooltipProvider delayDuration={0}>
        <Tooltip {...props}>
          <TooltipTrigger>Copy</TooltipTrigger>
          <TooltipContent>Copy path</TooltipContent>
        </Tooltip>
      </TooltipProvider>
    );
  }

  it("mounts the content when the tooltip first opens, and opens on focus as before", async () => {
    render(<CopyTooltip />);
    expect(portalRenders.count).toBe(0);

    fireEvent.focus(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Copy path");
    expect(portalRenders.count).toBeGreaterThan(0);

    fireEvent.blur(screen.getByRole("button", { name: "Copy" }));
    expect(screen.queryByRole("tooltip")).toBeNull();

    // The content stays mounted after the first open, and the next open shows it again.
    fireEvent.focus(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Copy path");
    expect(portalRenders.mounts).toBe(1);
    fireEvent.blur(screen.getByRole("button", { name: "Copy" }));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("shows an uncontrolled tooltip that starts open, then closes and reopens it", async () => {
    render(<CopyTooltip defaultOpen />);
    expect(screen.getByRole("tooltip")).toHaveTextContent("Copy path");

    fireEvent.blur(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    fireEvent.focus(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Copy path");
    expect(portalRenders.mounts).toBe(1);
  });

  function CallerControlledTooltip() {
    const [open, setOpen] = useState(false);
    return <CopyTooltip open={open} onOpenChange={setOpen} />;
  }

  it.each([
    ["its own", CopyTooltip],
    ["its caller's", CallerControlledTooltip],
  ])("stays closed on a click before the open has rendered, with %s state", async (_, Example) => {
    vi.useFakeTimers();
    try {
      render(<Example />);
      const trigger = screen.getByRole("button", { name: "Copy" });
      fireEvent.pointerMove(trigger);
      await act(async () => {
        vi.advanceTimersByTime(0);
        trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      });
      expect(screen.queryByRole("tooltip")).toBeNull();
      expect(trigger).toHaveAttribute("data-state", "closed");
    } finally {
      vi.useRealTimers();
    }
  });

  it("opens and closes a controlled tooltip that starts closed", () => {
    const { rerender } = render(<CopyTooltip open={false} />);
    expect(portalRenders.count).toBe(0);
    rerender(<CopyTooltip open />);
    expect(screen.getByRole("tooltip")).toHaveTextContent("Copy path");
    rerender(<CopyTooltip open={false} />);
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
