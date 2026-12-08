// A Needs-you "Review" on a prompt in Otto's own chat links to `/otto#prompt-<id>`. This
// scrolls Otto's chat to that approval card and flashes it, so the person answers it there.
// A prompt answered elsewhere says so and leaves Needs you.
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { toast } from "sonner";

import { useLocation } from "@/lib/routing";
import { type NeedsYouList, listNeedsYou } from "./ottoApi";
import { OTTO_QUERY_KEYS } from "./ottoQueries";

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

const listsPrompt = (list: NeedsYouList, promptId: string) =>
  list.items.some((item) => item.refs.elicitationId === promptId);

/**
 * On a `#prompt-<id>` link, scroll *chat* to that prompt's card once it renders, flash it and
 * move focus to it. Following the same link again does it again. When the prompt was already
 * answered, say so and drop it from Needs you.
 *
 * @param chat - Otto's chat, once it's on the page.
 * @param waitMs - How long to wait for a prompt the server still lists to show in the chat.
 */
export function useOttoPromptFocus(chat: HTMLElement | null, waitMs: number = WAIT_MS): void {
  const location = useLocation();
  const queryClient = useQueryClient();
  const client = useRef(queryClient);
  client.current = queryClient;

  useEffect(() => {
    const promptId = promptIdFromHash(location.hash);
    const root = chat;
    if (promptId === null || root === null) return;
    let done = false;
    let flash: ReturnType<typeof setTimeout> | undefined;
    let giveUp: ReturnType<typeof setTimeout> | undefined;
    let observer: MutationObserver | undefined;
    const stop = () => {
      done = true;
      observer?.disconnect();
      clearTimeout(giveUp);
    };
    const answered = () => {
      stop();
      toast("Already answered");
      const queries = client.current;
      queries.setQueryData<NeedsYouList>(OTTO_QUERY_KEYS.needsYou, (list) =>
        list
          ? { ...list, items: list.items.filter((item) => item.refs.elicitationId !== promptId) }
          : list,
      );
      void queries.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status });
    };
    const reveal = (card: HTMLElement) => {
      stop();
      if (card.dataset.state === "responded") {
        answered();
        return;
      }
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
    observer = new MutationObserver(() => {
      const card = findPrompt(root, promptId);
      if (card) reveal(card);
    });
    observer.observe(root, { childList: true, subtree: true });
    giveUp = setTimeout(() => {
      if (done) return;
      stop();
      toast("Couldn't find that prompt in Otto's chat. Try again.");
    }, waitMs);
    // Meanwhile, ask the server: a prompt it no longer lists was answered elsewhere.
    void client.current
      .fetchQuery({ queryKey: OTTO_QUERY_KEYS.needsYou, queryFn: listNeedsYou, staleTime: 0 })
      .then((list) => {
        if (!done && !listsPrompt(list, promptId)) answered();
      })
      .catch(() => {});
    return () => {
      stop();
      clearTimeout(flash);
    };
  }, [chat, location.hash, location.key, waitMs]);
}
