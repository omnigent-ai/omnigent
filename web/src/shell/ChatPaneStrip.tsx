// A terminal-first chat card's own row with floating panes, holding the Chat/Terminal switch
// and, at its start, the task preview. It hides while the agent pane's row holds the switch, as
// in Terminal, so the card has one toolbar; over the chat it floats, so the transcript scrolls up
// beneath it, unless it shows tasks, which keep it a row of its own above the thread.

import { useCallback, useLayoutEffect, useState } from "react";

import { cn } from "@/lib/utils";

import {
  claimChatPaneTasksHost,
  releaseChatPaneTasksHost,
  useChatPaneViewToggleHost,
  useChatPaneViewToggleHostRef,
} from "./chatPaneToolbarHost";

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
  const [tasksHost, setTasksHost] = useState<HTMLElement | null>(null);
  // The task preview joins this row only while the row shows, else it stays atop the thread.
  useLayoutEffect(() => {
    if (!tasksHost || !holdsSwitch) return;
    claimChatPaneTasksHost(conversationId, tasksHost, { fallback: true });
    return () => releaseChatPaneTasksHost(conversationId, tasksHost);
  }, [conversationId, tasksHost, holdsSwitch]);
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
        "has-[[data-chat-pane-tasks-host]:not(:empty)]:relative",
        !holdsSwitch && "hidden",
      )}
    >
      {/* With one pane there's nothing to tell it from, so only assistive tech hears its name. */}
      <span className="sr-only">Chat</span>
      {/* The row's free space; over the chat, clicks pass through it to all but the preview. */}
      <span
        ref={setTasksHost}
        data-chat-pane-tasks-host=""
        className="flex min-w-0 flex-1 items-center"
      />
      <span
        ref={viewToggleHostRef}
        data-chat-pane-view-toggle-host=""
        className="pointer-events-auto flex shrink-0 items-center empty:hidden"
      />
    </div>
  );
}
