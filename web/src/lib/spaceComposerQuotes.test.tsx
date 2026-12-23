import { act, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  type SpaceComposerQuote,
  type SpaceComposerQuoteDestination,
  queueSpaceComposerQuote,
  resetSpaceComposerQuotes,
  useSpaceComposerQuotes,
} from "./spaceComposerQuotes";

function Surface({
  sessionId,
  apply,
  destination,
}: {
  sessionId: string | null;
  apply: (quote: SpaceComposerQuote) => boolean;
  destination?: SpaceComposerQuoteDestination;
}) {
  useSpaceComposerQuotes(sessionId, apply, destination);
  return null;
}

afterEach(() => {
  resetSpaceComposerQuotes();
  vi.useRealTimers();
});

describe("space composer quotes", () => {
  it("gives each quote only to the composer it was queued for", () => {
    const page = vi.fn((_quote: SpaceComposerQuote) => true);
    const panel = vi.fn((_quote: SpaceComposerQuote) => true);
    act(() => queueSpaceComposerQuote("conv_1", "reply", "for the panel", "session_panel"));
    // The session page opening first leaves the panel's quote queued.
    const pageView = render(<Surface sessionId="conv_1" apply={page} />);
    act(() => queueSpaceComposerQuote("conv_1", "reply", "for the page"));
    expect(page.mock.calls.map(([quote]) => quote.text)).toEqual(["for the page"]);
    pageView.unmount();

    render(<Surface sessionId="conv_1" apply={panel} destination="session_panel" />);
    expect(panel.mock.calls.map(([quote]) => quote.text)).toEqual(["for the panel"]);
  });

  it("adds quotes for this session in order and leaves other sessions' quotes", () => {
    const apply = vi.fn((_quote: SpaceComposerQuote) => true);
    render(<Surface sessionId="conv_1" apply={apply} />);

    act(() => {
      queueSpaceComposerQuote("conv_1", "reply", "first");
      queueSpaceComposerQuote("conv_2", "reply", "elsewhere");
      queueSpaceComposerQuote("conv_1", "side_chat", "second");
    });

    expect(apply.mock.calls.map(([quote]) => [quote.kind, quote.text])).toEqual([
      ["reply", "first"],
      ["side_chat", "second"],
    ]);
  });

  it("keeps a quote until the composer can take it, then adds it once", () => {
    let ready = false;
    const apply = vi.fn((_quote: SpaceComposerQuote) => ready);
    const { rerender } = render(<Surface sessionId="conv_1" apply={apply} />);
    act(() => queueSpaceComposerQuote("conv_1", "reply", "waiting"));
    expect(apply).toHaveBeenCalledTimes(1);

    ready = true;
    rerender(<Surface sessionId="conv_1" apply={apply} />);
    rerender(<Surface sessionId="conv_1" apply={apply} />);
    expect(apply).toHaveBeenCalledTimes(2);
  });

  it("waits for its session, and drops a quote that session never shows", () => {
    vi.useFakeTimers();
    act(() => queueSpaceComposerQuote("conv_1", "reply", "stale"));
    const apply = vi.fn(() => true);
    const { rerender } = render(<Surface sessionId={null} apply={apply} />);
    expect(apply).not.toHaveBeenCalled();

    vi.advanceTimersByTime(61_000);
    rerender(<Surface sessionId="conv_1" apply={apply} />);
    expect(apply).not.toHaveBeenCalled();
  });
});
