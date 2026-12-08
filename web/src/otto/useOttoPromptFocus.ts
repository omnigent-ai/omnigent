// A Needs-you "Review" on a prompt in Otto's own chat links to `/otto#prompt-<id>`. This
// scrolls Otto's chat to that approval card and flashes it, so the person answers it there.
import { useEffect } from "react";

import { useLocation } from "@/lib/routing";

const HIGHLIGHT_CLASSES = ["animate-message-highlight", "rounded-lg"];
/** How long the card flashes. */
const HIGHLIGHT_MS = 2_000;
/** How long to wait for the card while Otto's chat loads. */
const WAIT_MS = 10_000;

/** The prompt a `#prompt-<id>` link names, or null. */
export function promptIdFromHash(hash: string): string | null {
  const match = /^#prompt-(.+)$/.exec(hash);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return null;
  }
}

function findPrompt(root: HTMLElement, promptId: string): HTMLElement | null {
  for (const node of root.querySelectorAll<HTMLElement>("[data-elicitation-id]")) {
    if (node.dataset.elicitationId === promptId) return node;
  }
  return null;
}

/**
 * On a `#prompt-<id>` link, scroll *chat* to that prompt's card once it renders, flash it and
 * move focus to it. Following the same link again does it again.
 *
 * @param chat - Otto's chat, once it's on the page.
 */
export function useOttoPromptFocus(chat: HTMLElement | null): void {
  const location = useLocation();
  useEffect(() => {
    const promptId = promptIdFromHash(location.hash);
    const root = chat;
    if (promptId === null || root === null) return;
    let flash: ReturnType<typeof setTimeout> | undefined;
    const reveal = (card: HTMLElement) => {
      card.scrollIntoView?.({ block: "center", behavior: "smooth" });
      card.tabIndex = -1;
      card.focus({ preventScroll: true });
      card.classList.add(...HIGHLIGHT_CLASSES);
      flash = setTimeout(() => card.classList.remove(...HIGHLIGHT_CLASSES), HIGHLIGHT_MS);
    };
    const found = findPrompt(root, promptId);
    if (found) {
      reveal(found);
      return () => clearTimeout(flash);
    }
    // Otto's chat may still be loading: reveal the card when it appears.
    const observer = new MutationObserver(() => {
      const card = findPrompt(root, promptId);
      if (!card) return;
      observer.disconnect();
      reveal(card);
    });
    observer.observe(root, { childList: true, subtree: true });
    const giveUp = setTimeout(() => observer.disconnect(), WAIT_MS);
    return () => {
      observer.disconnect();
      clearTimeout(giveUp);
      clearTimeout(flash);
    };
  }, [chat, location.hash, location.key]);
}
