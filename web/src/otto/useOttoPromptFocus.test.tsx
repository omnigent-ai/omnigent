import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Link } from "@/lib/routing";
import type { NeedsYouItem, NeedsYouList } from "./ottoApi";
import type * as OttoApiModule from "./ottoApi";
import { listNeedsYou } from "./ottoApi";
import { OTTO_QUERY_KEYS } from "./ottoQueries";
import { renderWithOtto } from "./testUtils";
import { promptIdFromHash, useOttoPromptFocus } from "./useOttoPromptFocus";

vi.mock("./ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  listNeedsYou: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: vi.fn() }));

const PROMPT = "elicit 1";
const LINK = "/otto#prompt-elicit%201";

const waiting: NeedsYouItem = {
  id: `approval:otto:${PROMPT}`,
  kind: "approval",
  title: "Approve a new automation: Slack mentions intake",
  where: "Otto",
  waitingSinceMs: 1_000,
  why: null,
  href: LINK,
  refs: { ticketId: null, sessionId: "otto", elicitationId: PROMPT },
};
const listed = (items: NeedsYouItem[]): NeedsYouList => ({ items, hasMore: false, dismissed: [] });

/** Otto's chat as the page has it: a container, with the approval card once it has loaded. */
function Chat({
  initiallyLoaded = true,
  state = "pending",
  waitMs,
}: {
  initiallyLoaded?: boolean;
  state?: "pending" | "responded";
  waitMs?: number;
}) {
  const [chat, setChat] = useState<HTMLDivElement | null>(null);
  const [loaded, setLoaded] = useState(initiallyLoaded);
  useOttoPromptFocus(chat, waitMs);
  return (
    <div ref={setChat}>
      <button type="button" onClick={() => setLoaded(true)}>
        Load
      </button>
      <div data-elicitation-id="other">Another prompt</div>
      {loaded && (
        <div data-testid="approval-card" data-state={state} data-elicitation-id={PROMPT}>
          Approve a new automation
        </div>
      )}
      <Link to={LINK}>Review</Link>
    </div>
  );
}

const scrolled = vi.fn();

beforeEach(() => {
  scrolled.mockReset();
  Element.prototype.scrollIntoView = scrolled;
  vi.mocked(toast).mockReset();
  vi.mocked(listNeedsYou)
    .mockReset()
    .mockResolvedValue(listed([waiting]));
});
afterEach(cleanup);

describe("Review on a prompt in Otto's chat", () => {
  it("reads the prompt a link names", () => {
    expect(promptIdFromHash("#prompt-elicit%201")).toBe(PROMPT);
    expect(promptIdFromHash("#other")).toBeNull();
    expect(promptIdFromHash("")).toBeNull();
  });

  it("scrolls to the prompt, flashes it and moves focus to it", () => {
    renderWithOtto(<Chat />, { path: LINK });

    const card = screen.getByTestId("approval-card");
    expect(scrolled).toHaveBeenCalledTimes(1);
    expect(scrolled.mock.contexts[0]).toBe(card);
    expect(card).toHaveClass("animate-message-highlight");
    expect(card).toHaveFocus();
  });

  it("waits for a prompt the server still lists while Otto's chat loads", async () => {
    renderWithOtto(<Chat initiallyLoaded={false} />, { path: LINK });
    await waitFor(() => expect(listNeedsYou).toHaveBeenCalled());
    expect(scrolled).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Load" }));

    await waitFor(() => expect(scrolled).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("approval-card")).toHaveClass("animate-message-highlight");
    expect(toast).not.toHaveBeenCalled();
  });

  it("does it again when the same Review is followed again", async () => {
    renderWithOtto(<Chat />, { path: LINK });
    expect(scrolled).toHaveBeenCalledTimes(1);

    await act(async () => {
      await userEvent.click(screen.getByRole("link", { name: "Review" }));
    });

    expect(scrolled).toHaveBeenCalledTimes(2);
  });
});

describe("Review on a prompt that was already answered", () => {
  it("says so when its card shows it answered", () => {
    renderWithOtto(<Chat state="responded" />, { path: LINK });

    expect(toast).toHaveBeenCalledWith("Already answered");
    expect(scrolled).not.toHaveBeenCalled();
  });

  it("says so at once when the server no longer lists it, without waiting for the chat", async () => {
    vi.mocked(listNeedsYou).mockResolvedValue(listed([]));
    const { queryClient } = renderWithOtto(<Chat initiallyLoaded={false} />, { path: LINK });

    await waitFor(() => expect(toast).toHaveBeenCalledWith("Already answered"));
    expect(queryClient.getQueryData<NeedsYouList>(OTTO_QUERY_KEYS.needsYou)?.items).toEqual([]);
    expect(scrolled).not.toHaveBeenCalled();
  });

  it("says it couldn't find a prompt the server still lists but the chat never shows", async () => {
    renderWithOtto(<Chat initiallyLoaded={false} waitMs={30} />, { path: LINK });

    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Couldn't find that prompt in Otto's chat. Try again."),
    );
    expect(toast).not.toHaveBeenCalledWith("Already answered");
  });
});
