// Tests for QueuedMessagesStrip — the presentational strip above the composer
// listing messages queued while the agent is busy. It's a pure prop-driven
// component (no store access), so we exercise it with plain props.

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { QueuedMessage } from "@/store/chatStore";
import {
  QueuedMessagesStrip,
  queuedMessageCollisionDetection,
  restrictToQueuedList,
} from "./QueuedMessagesStrip";

const msg = (queueId: string, text: string): QueuedMessage => ({
  queueId,
  text,
  conversationId: "conv_abc",
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("QueuedMessagesStrip", () => {
  it.each([
    ["attachment only, named", "", "Screenshot 2026-09-18 at 11.49.24 AM.png"],
    ["attachment only, unnamed", "", ""],
    ["short text, named", "Hey", "Screenshot 2026-09-18 at 11.49.24 AM.png"],
    ["short text, unnamed", "Hey", ""],
    [
      "long text, named",
      "Compare these screenshots. ".repeat(30).trim(),
      "Screenshot 2026-09-18 at 11.49.24 AM.png",
    ],
    ["long text, unnamed", "Compare these screenshots. ".repeat(30).trim(), ""],
  ])("owns the queued attachment row contract: %s", (_case, text, filename) => {
    const filenames = [filename, "after.png", "notes.txt"];
    const expectedNames = [filename || "image.png", "after.png", "notes.txt"];
    render(
      <QueuedMessagesStrip
        messages={[
          {
            ...msg("q_1", text),
            files: filenames.map(
              (name, index) => new File([], name, { type: index < 2 ? "image/png" : "text/plain" }),
            ),
          },
        ]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );

    const chip = screen.getByTestId("queued-message-attachments");
    expect(chip).toHaveAttribute("title", expectedNames.join("\n"));
    expect(screen.getByText(expectedNames[0]!)).toHaveClass("min-w-6", "truncate");
    expect(screen.getByText("+2")).toBeInTheDocument();
    if (text) {
      const preview = screen.getByText(text);
      expect(preview).toHaveClass("truncate");
      expect(preview).toHaveAttribute("title", text);
      expect(preview.parentElement).toBe(chip.parentElement);
    } else {
      expect(chip.parentElement?.children).toHaveLength(1);
    }
  });

  it("renders nothing when the queue is empty", () => {
    const { container } = render(
      <QueuedMessagesStrip messages={[]} onDelete={vi.fn()} onEdit={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders one row per queued message, in order", () => {
    render(
      <QueuedMessagesStrip
        messages={[msg("q_1", "first"), msg("q_2", "second")]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByText("first")).toBeInTheDocument();
    expect(screen.getByText("second")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Queued messages" })).toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
  });

  it("keeps the full message available when the visible preview truncates", () => {
    const text = "A long queued message that cannot fit on one line";
    render(
      <QueuedMessagesStrip messages={[msg("q_1", text)]} onDelete={vi.fn()} onEdit={vi.fn()} />,
    );
    expect(screen.getByText(text)).toHaveAttribute("title", text);
    expect(screen.getByText(text)).toHaveClass("truncate");
  });

  it.each([
    ["screenshot.png", "image/png"],
    ["report.pdf", "application/pdf"],
    ["notes.txt", "text/plain"],
  ])("shows the filename for an attachment-only message: %s", (name, type) => {
    render(
      <QueuedMessagesStrip
        messages={[{ ...msg("q_1", ""), files: [new File([], name, { type })] }]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByText(name)).toBeInTheDocument();
  });

  it.each(["", "Look at these"])(
    "shows one filename and an overflow count with all filenames on hover (text: %j)",
    (text) => {
      const filenames = ["Screenshot before the layout change.png", "after.png", "notes.txt"];
      render(
        <QueuedMessagesStrip
          messages={[{ ...msg("q_1", text), files: filenames.map((name) => new File([], name)) }]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
        />,
      );
      const chip = screen.getByTestId("queued-message-attachments");
      expect(screen.getByText(filenames[0]!)).toHaveClass("truncate");
      expect(screen.getByText("+2")).toHaveAttribute("aria-hidden", "true");
      expect(chip).toHaveAttribute("title", filenames.join("\n"));
      expect(chip.querySelector(".sr-only")).toHaveTextContent("after.png, notes.txt");
    },
  );

  it("shows filenames when the message text is only whitespace", () => {
    render(
      <QueuedMessagesStrip
        messages={[{ ...msg("q_1", " \n\t "), files: [new File([], "screenshot.png")] }]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByText("screenshot.png")).toBeInTheDocument();
  });

  it.each(["", "Look at this"])(
    "uses the composer/upload filename for an unnamed attachment (text: %j)",
    (text) => {
      render(
        <QueuedMessagesStrip
          messages={[{ ...msg("q_1", text), files: [new File([], "")] }]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
        />,
      );
      expect(screen.getByText("image.png")).toBeInTheDocument();
      expect(screen.getByTestId("queued-message-attachments")).toHaveAttribute(
        "title",
        "image.png",
      );
    },
  );

  it.each([
    ["short", "Look at this"],
    ["long", "Explain the layout in this screenshot. ".repeat(30).trim()],
  ])("keeps separate truncating previews for %s text and attachments", (_length, text) => {
    render(
      <QueuedMessagesStrip
        messages={[{ ...msg("q_1", text), files: [new File([], "screenshot.png")] }]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    const textPreview = screen.getByText(text);
    const attachmentPreview = screen.getByText("screenshot.png");
    expect(textPreview).toHaveClass("truncate");
    expect(textPreview).toHaveAttribute("title", text);
    expect(attachmentPreview).toHaveClass("truncate");
    const chip = screen.getByTestId("queued-message-attachments");
    expect(chip).toHaveAttribute("title", "screenshot.png");
    expect(chip).toHaveClass("shrink-0");
    expect(chip.parentElement).toBe(textPreview.parentElement);
  });

  it("does not render an attachment chip for a text-only message", () => {
    render(
      <QueuedMessagesStrip
        messages={[{ ...msg("q_1", "Just text"), files: [] }]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByText("Just text")).toBeInTheDocument();
    expect(screen.queryByTestId("queued-message-attachments")).not.toBeInTheDocument();
  });

  it("keeps the filename visible when text is added to an attachment-only queue entry", () => {
    const file = new File([], "screenshot.png", { type: "image/png" });
    const props = { onDelete: vi.fn(), onEdit: vi.fn() };
    const { rerender } = render(
      <QueuedMessagesStrip {...props} messages={[{ ...msg("q_1", ""), files: [file] }]} />,
    );
    expect(screen.getByText(file.name)).toBeInTheDocument();
    rerender(
      <QueuedMessagesStrip {...props} messages={[{ ...msg("q_1", "Hey"), files: [file] }]} />,
    );
    expect(screen.getByText("Hey")).toBeInTheDocument();
    expect(screen.getByText(file.name)).toBeInTheDocument();
    expect(screen.queryByText("+0")).not.toBeInTheDocument();
  });

  it("calls onDelete with the row's queueId when its remove button is clicked", () => {
    const onDelete = vi.fn();
    render(
      <QueuedMessagesStrip
        messages={[msg("q_1", "first"), msg("q_2", "second")]}
        onDelete={onDelete}
        onEdit={vi.fn()}
      />,
    );
    const buttons = screen.getAllByRole("button", { name: "Remove queued message" });
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[1]!);
    expect(onDelete).toHaveBeenCalledTimes(1);
    expect(onDelete).toHaveBeenCalledWith("q_2");
  });

  it("calls onEdit with the row's queueId when its edit button is clicked", () => {
    const onEdit = vi.fn();
    render(
      <QueuedMessagesStrip
        messages={[msg("q_1", "first"), msg("q_2", "second")]}
        onDelete={vi.fn()}
        onEdit={onEdit}
      />,
    );
    const buttons = screen.getAllByRole("button", { name: "Edit queued message" });
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[0]!);
    expect(onEdit).toHaveBeenCalledTimes(1);
    expect(onEdit).toHaveBeenCalledWith("q_1");
  });

  it("shows no steer button when onSteer is omitted", () => {
    render(
      <QueuedMessagesStrip messages={[msg("q_1", "first")]} onDelete={vi.fn()} onEdit={vi.fn()} />,
    );
    expect(screen.queryByRole("button", { name: "Send queued message now" })).toBeNull();
  });

  it("calls onSteer with the row's queueId when its steer button is clicked", () => {
    const onSteer = vi.fn();
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[msg("q_1", "first"), msg("q_2", "second")]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={onSteer}
        />
      </TooltipProvider>,
    );
    const buttons = screen.getAllByRole("button", { name: "Send queued message now" });
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[1]!);
    expect(onSteer).toHaveBeenCalledTimes(1);
    expect(onSteer).toHaveBeenCalledWith("q_2");
  });

  it("disables send-now on every row while a message waits for its host", () => {
    const onSteer = vi.fn();
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[
            msg("q_1", "before"),
            { ...msg("q_2", "held"), waitingForHost: true },
            msg("q_3", "after"),
          ]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={onSteer}
        />
      </TooltipProvider>,
    );
    const [before, held, after] = screen.getAllByRole("button", {
      name: "Send queued message now",
    });
    expect(before).toBeDisabled();
    expect(held).toBeDisabled();
    expect(after).toBeDisabled();
    fireEvent.click(before!);
    expect(onSteer).not.toHaveBeenCalled();
  });

  it("counts down a rate-limited message's resend and holds the queue meanwhile", () => {
    vi.useFakeTimers({ now: 1_000_000 });
    try {
      const onEdit = vi.fn();
      render(
        <TooltipProvider>
          <QueuedMessagesStrip
            messages={[
              {
                ...msg("q_1", "held"),
                rateLimit: { retries: 1, since: 1_000_000, resendAt: 1_002_500, order: 1 },
              },
              msg("q_2", "after"),
            ]}
            onDelete={vi.fn()}
            onEdit={onEdit}
            onSteer={vi.fn()}
          />
        </TooltipProvider>,
      );
      const label = screen.getByTestId("queued-message-rate-limited");
      expect(label).toHaveTextContent("Rate limited, sending in 3s");
      act(() => vi.advanceTimersByTime(1_000));
      expect(label).toHaveTextContent("Rate limited, sending in 2s");
      act(() => vi.advanceTimersByTime(2_000));
      expect(label).toHaveTextContent("Rate limited, sending…");
      for (const steer of screen.getAllByRole("button", { name: "Send queued message now" })) {
        expect(steer).toBeDisabled();
      }
      // Editing is how the user cancels the wait: the text goes back to the composer.
      fireEvent.click(screen.getAllByRole("button", { name: "Edit queued message" })[0]!);
      expect(onEdit).toHaveBeenCalledWith("q_1");
    } finally {
      vi.useRealTimers();
    }
  });

  it("marks failed messages and offers an explicit retry", () => {
    const onSteer = vi.fn();
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[{ ...msg("q_failed", "Keep this message"), requiresRetry: true }]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={onSteer}
        />
      </TooltipProvider>,
    );
    expect(screen.getByText("Send failed")).toBeInTheDocument();
    expect(screen.getByText("Keep this message")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry queued message" }));
    expect(onSteer).toHaveBeenCalledWith("q_failed");
  });

  it("marks a message that ran out of rate-limit retries calmly, with an explicit retry", () => {
    const onSteer = vi.fn();
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[
            {
              ...msg("q_limited", "Keep this message"),
              requiresRetry: true,
              rateLimit: { retries: 4, since: 1, resendAt: null, order: 1 },
            },
          ]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={onSteer}
        />
      </TooltipProvider>,
    );
    expect(screen.getByTestId("queued-message-rate-limited")).toHaveTextContent("Rate limited");
    expect(screen.queryByText("Send failed")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry queued message" }));
    expect(onSteer).toHaveBeenCalledWith("q_limited");
  });

  it("blocks sending past a message that ran out of rate-limit retries, but not its Retry", () => {
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[
            {
              ...msg("q_a", "A"),
              requiresRetry: true,
              rateLimit: { retries: 4, since: 1, resendAt: null, order: 1 },
            },
            msg("q_b", "B"),
          ]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={vi.fn()}
        />
      </TooltipProvider>,
    );
    expect(screen.getByRole("button", { name: "Retry queued message" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Send queued message now" })).toBeDisabled();
  });

  it("labels a rate-limited resend that failed otherwise as a failure, keeping its Retry first", () => {
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[
            {
              ...msg("q_a", "A"),
              requiresRetry: true,
              rateLimit: { retries: 1, since: 1, resendAt: null, order: 1, failed: true },
            },
            { ...msg("q_b", "B"), rateLimit: { retries: 0, resendAt: null, order: 2 } },
          ]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={vi.fn()}
        />
      </TooltipProvider>,
    );
    expect(screen.getByText("Send failed")).toBeInTheDocument();
    expect(screen.queryByTestId("queued-message-rate-limited")).toBeNull();
    expect(screen.getByRole("button", { name: "Retry queued message" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Send queued message now" })).toBeDisabled();
  });

  it("keeps Send now blocked on a row dragged above a message waiting for its Retry", () => {
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[
            msg("q_b", "B"),
            {
              ...msg("q_a", "A"),
              requiresRetry: true,
              rateLimit: { retries: 4, since: 1, resendAt: null, order: 1 },
            },
          ]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={vi.fn()}
        />
      </TooltipProvider>,
    );
    expect(screen.getByRole("button", { name: "Send queued message now" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Retry queued message" })).toBeEnabled();
  });

  it("gives every row action a 44px mobile tap target with a composer-sized icon", () => {
    render(
      <TooltipProvider>
        <QueuedMessagesStrip
          messages={[msg("q_1", "first")]}
          onDelete={vi.fn()}
          onEdit={vi.fn()}
          onSteer={vi.fn()}
          onReorder={vi.fn()}
        />
      </TooltipProvider>,
    );
    const actionNames = [
      "Reorder queued message",
      "Edit queued message",
      "Send queued message now",
      "Remove queued message",
    ];
    expect(
      screen.getAllByRole("button").map((button) => button.getAttribute("aria-label")),
    ).toEqual(actionNames);
    for (const name of actionNames) {
      const button = screen.getByRole("button", { name });
      // Keep the 44px touch target while matching the composer's 16px glyphs.
      expect(button, name).toHaveClass("max-md:size-11");
      expect(button.querySelector("svg"), name).toHaveClass("max-md:size-4");
    }
  });

  it("shows a drag handle per row only when onReorder is provided", () => {
    const { rerender } = render(
      <QueuedMessagesStrip messages={[msg("q_1", "first")]} onDelete={vi.fn()} onEdit={vi.fn()} />,
    );
    // No reorder handler → no grip (the row shows the clock icon instead).
    expect(screen.queryByRole("button", { name: "Reorder queued message" })).toBeNull();

    rerender(
      <QueuedMessagesStrip
        messages={[msg("q_1", "first"), msg("q_2", "second")]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
        onReorder={vi.fn()}
      />,
    );
    const handles = screen.getAllByRole("button", { name: "Reorder queued message" });
    expect(handles).toHaveLength(2);
    expect(handles[0]).toHaveAttribute("tabindex", "0");
    expect(handles[0]).toHaveAttribute("aria-describedby");
  });

  it("does not collide pointer drags abandoned outside queued rows", () => {
    const rowRect = {
      x: 0,
      y: 0,
      top: 0,
      right: 300,
      bottom: 24,
      left: 0,
      width: 300,
      height: 24,
    };
    const args = {
      active: { id: "q_1" },
      collisionRect: rowRect,
      droppableContainers: [{ id: "q_2" }],
      droppableRects: new Map([["q_2", rowRect]]),
      pointerCoordinates: { x: 500, y: 500 },
    } as unknown as Parameters<typeof queuedMessageCollisionDetection>[0];

    expect(queuedMessageCollisionDetection(args)).toEqual([]);
  });

  it("keeps the dragged row vertical and inside the queued list", () => {
    const box = (top: number, bottom: number) =>
      ({ top, bottom, left: 0, right: 300, width: 300, height: bottom - top }) as const;
    const restrict = (y: number) =>
      restrictToQueuedList({
        transform: { x: 30, y, scaleX: 1, scaleY: 1 },
        draggingNodeRect: box(48, 92),
        scrollableAncestorRects: [box(0, 128)],
      } as unknown as Parameters<typeof restrictToQueuedList>[0]);

    expect(restrict(-20)).toMatchObject({ x: 0, y: -20 });
    expect(restrict(-80)).toMatchObject({ x: 0, y: -48 });
    expect(restrict(80)).toMatchObject({ x: 0, y: 36 });
  });

  it("calls onReorder after moving a queued message with the keyboard", async () => {
    const onReorder = vi.fn();
    render(
      <QueuedMessagesStrip
        messages={[msg("q_1", "first"), msg("q_2", "second"), msg("q_3", "third")]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
        onReorder={onReorder}
      />,
    );

    const handles = screen.getAllByRole("button", { name: "Reorder queued message" });
    const rows = screen.getAllByRole("listitem");
    const rect = (top: number, width: number) =>
      ({
        x: 0,
        y: top,
        top,
        right: width,
        bottom: top + 24,
        left: 0,
        width,
        height: 24,
        toJSON: () => ({}),
      }) as DOMRect;
    rows.forEach((row, index) =>
      vi.spyOn(row, "getBoundingClientRect").mockReturnValue(rect(index * 32, 300)),
    );
    handles.forEach((handle, index) =>
      vi.spyOn(handle, "getBoundingClientRect").mockReturnValue(rect(index * 32, 24)),
    );
    vi.spyOn(screen.getByRole("list"), "getBoundingClientRect").mockReturnValue({
      ...rect(0, 300),
      bottom: 96,
      height: 96,
    });

    const handle = handles[0]!;
    handle.focus();
    fireEvent.keyDown(handle, { key: " ", code: "Space" });
    await waitFor(() => expect(handle).toHaveAttribute("aria-pressed", "true"));
    fireEvent.keyDown(handle, { key: "ArrowDown", code: "ArrowDown" });
    fireEvent.keyDown(handle, { key: " ", code: "Space" });

    await waitFor(() => expect(onReorder).toHaveBeenCalledWith("q_1", "q_3"));
  });

  it("reorders on a touch long-press drag and keeps WebKit's long-press UI off the rows", async () => {
    const onReorder = vi.fn();
    render(
      <QueuedMessagesStrip
        messages={[msg("q_1", "first"), msg("q_2", "second")]}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
        onReorder={onReorder}
      />,
    );
    const rows = screen.getAllByRole("listitem");
    const handles = screen.getAllByRole("button", { name: "Reorder queued message" });
    for (const row of rows) {
      expect(row).toHaveClass("select-none", "[-webkit-touch-callout:none]");
    }
    const rect = (top: number) =>
      ({
        x: 0,
        y: top,
        top,
        right: 300,
        bottom: top + 44,
        left: 0,
        width: 300,
        height: 44,
        toJSON: () => ({}),
      }) as DOMRect;
    rows.forEach((row, index) =>
      vi.spyOn(row, "getBoundingClientRect").mockReturnValue(rect(index * 48)),
    );
    const list = screen.getByRole("list");
    // jsdom doesn't load Tailwind, so give the list its scroll overflow inline.
    list.style.overflowY = "auto";
    vi.spyOn(list, "getBoundingClientRect").mockReturnValue({
      ...rect(0),
      bottom: 100,
      height: 100,
    });

    const touch = (y: number) => ({ clientX: 20, clientY: y });
    fireEvent.touchStart(handles[1]!, { touches: [touch(70)] });
    // Hold past the TouchSensor's 250ms delay before moving.
    await waitFor(() => expect(handles[1]).toHaveAttribute("aria-pressed", "true"), {
      timeout: 1000,
    });
    fireEvent.touchMove(handles[1]!, { touches: [touch(40)] });
    fireEvent.touchMove(handles[1]!, { touches: [touch(20)] });
    // The row follows the finger up but stops at the list's top edge (-48px).
    await waitFor(() => expect(rows[1]!.style.transform).toBe("translate3d(0, -48px, 0)"));
    fireEvent.touchEnd(handles[1]!, { changedTouches: [touch(20)] });

    await waitFor(() => expect(onReorder).toHaveBeenCalledWith("q_2", "q_1"));
    expect(rows[1]!.style.transform).toBe("");
  });

  it("caps and scrolls a long backlog instead of growing the composer stack", () => {
    render(
      <QueuedMessagesStrip
        messages={Array.from({ length: 12 }, (_, index) => msg(`q_${index}`, `queued ${index}`))}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.getByRole("list", { name: "Queued messages" })).toHaveClass(
      "max-h-32",
      "overflow-y-auto",
      "overscroll-contain",
    );
  });

  it("shows the ↑ chord on the edit tooltip of the row an empty composer recalls", async () => {
    const queue = [msg("q_1", "first"), msg("q_2", "second")];
    const { unmount } = render(
      <QueuedMessagesStrip
        messages={queue}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
        arrowUpRecallQueueId="q_2"
      />,
    );
    fireEvent.pointerMove(screen.getAllByRole("button", { name: "Edit queued message" })[1]!, {
      pointerType: "mouse",
    });
    const recallTooltip = await screen.findByRole("tooltip");
    expect(recallTooltip).toHaveTextContent("Edit queued message");
    expect(tooltipKeys(recallTooltip)).toEqual(["↑"]);
    unmount();

    render(
      <QueuedMessagesStrip
        messages={queue}
        onDelete={vi.fn()}
        onEdit={vi.fn()}
        arrowUpRecallQueueId="q_2"
      />,
    );
    fireEvent.pointerMove(screen.getAllByRole("button", { name: "Edit queued message" })[0]!, {
      pointerType: "mouse",
    });
    const plainTooltip = await screen.findByRole("tooltip");
    expect(plainTooltip).toHaveTextContent("Edit queued message");
    expect(tooltipKeys(plainTooltip)).toEqual([]);
  });
});

/** The chord chips inside a tooltip, in display order. */
function tooltipKeys(tooltip: HTMLElement): string[] {
  return Array.from(tooltip.querySelectorAll('[data-slot="kbd"]')).map(
    (key) => key.textContent ?? "",
  );
}
