// The chat pane's own row with floating panes, at the top of a terminal-first session's card:
// it names the pane and holds the Chat/Terminal switch at its end, moved from the header. While
// the agent pane's row holds the switch instead, as Terminal shows it, this row hides, so the
// card has one toolbar. Over the chat it floats with no band of its own, so the transcript
// scrolls up to the card's top under it.

import { useCallback, useState } from "react";

import { cn } from "@/lib/utils";

import { useChatPaneViewToggleHost, useChatPaneViewToggleHostRef } from "./chatPaneToolbarHost";

export function ChatPaneStrip({
  conversationId,
  overChat,
}: {
  conversationId: string;
  /** The chat shows below it, rather than the terminal, so it floats over the transcript. */
  overChat: boolean;
}) {
  // A fallback: a pane row that holds the switch keeps it, whichever of the two mounted last.
  const claim = useChatPaneViewToggleHostRef(conversationId, { fallback: true });
  const [ownHost, setOwnHost] = useState<HTMLElement | null>(null);
  const viewToggleHostRef = useCallback(
    (element: HTMLElement | null) => {
      claim(element);
      setOwnHost(element);
    },
    [claim],
  );
  const host = useChatPaneViewToggleHost(conversationId);
  // Kept mounted while hidden, so its claim returns the switch here when the pane's row goes.
  const holdsSwitch = ownHost === null || host === ownHost;
  return (
    <div
      role="group"
      aria-label="Chat pane"
      data-chat-pane-strip=""
      data-over-chat={overChat ? "" : undefined}
      hidden={!holdsSwitch}
      className={cn(
        "z-10 flex h-7 shrink-0 items-center gap-1 px-1 text-xs",
        // Clicks pass through to the transcript everywhere but the switch.
        overChat ? "pointer-events-none absolute inset-x-0 top-0" : "relative",
        !holdsSwitch && "hidden",
      )}
    >
      {/* With one pane there's nothing to tell it from, so only assistive tech hears its name. */}
      <span className="sr-only">Chat</span>
      <span className="flex-1" />
      <span
        ref={viewToggleHostRef}
        data-chat-pane-view-toggle-host=""
        className="pointer-events-auto flex shrink-0 items-center empty:hidden"
      />
    </div>
  );
}
