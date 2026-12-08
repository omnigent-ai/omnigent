import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { Link } from "@/lib/routing";
import { renderWithOtto } from "./testUtils";
import { promptIdFromHash, useOttoPromptFocus } from "./useOttoPromptFocus";

/** Otto's chat as the page has it: a container, with the approval card once it has loaded. */
function Chat({ initiallyLoaded = true }: { initiallyLoaded?: boolean }) {
  const [chat, setChat] = useState<HTMLDivElement | null>(null);
  const [loaded, setLoaded] = useState(initiallyLoaded);
  useOttoPromptFocus(chat);
  return (
    <div ref={setChat}>
      <button type="button" onClick={() => setLoaded(true)}>
        Load
      </button>
      <div data-elicitation-id="other">Another prompt</div>
      {loaded && (
        <div data-testid="approval-card" data-elicitation-id="elicit 1">
          Approve a new automation
        </div>
      )}
      <Link to="/otto#prompt-elicit%201">Review</Link>
    </div>
  );
}

const scrolled = vi.fn();

beforeEach(() => {
  scrolled.mockReset();
  Element.prototype.scrollIntoView = scrolled;
});
afterEach(cleanup);

describe("Review on a prompt in Otto's chat", () => {
  it("reads the prompt a link names", () => {
    expect(promptIdFromHash("#prompt-elicit%201")).toBe("elicit 1");
    expect(promptIdFromHash("#other")).toBeNull();
    expect(promptIdFromHash("")).toBeNull();
  });

  it("scrolls to the prompt, flashes it and moves focus to it", () => {
    renderWithOtto(<Chat />, { path: "/otto#prompt-elicit%201" });

    const card = screen.getByTestId("approval-card");
    expect(scrolled).toHaveBeenCalledTimes(1);
    expect(scrolled.mock.contexts[0]).toBe(card);
    expect(card).toHaveClass("animate-message-highlight");
    expect(card).toHaveFocus();
  });

  it("waits for the prompt while Otto's chat loads", async () => {
    renderWithOtto(<Chat initiallyLoaded={false} />, { path: "/otto#prompt-elicit%201" });
    expect(scrolled).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Load" }));

    await waitFor(() => expect(scrolled).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("approval-card")).toHaveClass("animate-message-highlight");
  });

  it("does it again when the same Review is followed again", async () => {
    renderWithOtto(<Chat />, { path: "/otto#prompt-elicit%201" });
    expect(scrolled).toHaveBeenCalledTimes(1);

    await act(async () => {
      await userEvent.click(screen.getByRole("link", { name: "Review" }));
    });

    expect(scrolled).toHaveBeenCalledTimes(2);
  });
});
