// Questions an agent left in the Inbox, shown where the viewer already is: in the session
// that asked them, and as a desktop notification when a new one arrives.

import { ChevronDownIcon, CircleHelpIcon } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { DecisionForm } from "@/components/inbox/InboxAnswer";
import { useOptionalInboxItems } from "@/hooks/useSidebarData";
import { showNotification } from "@/lib/browserNotifications";
import { openQuestions } from "@/lib/openQuestions";
import { useLocation, useNavigate } from "@/lib/routing";
import { isSessionMuted } from "@/lib/sessionMute";
import { cn } from "@/lib/utils";
import { CHAT_COLUMN_WIDTH } from "@/pages/chatLayout";

/** What this session asked and still waits to hear, answerable here as in the Inbox. */
export function SessionQuestions({ sessionId }: { sessionId: string | null | undefined }) {
  const inbox = useOptionalInboxItems();
  const [openId, setOpenId] = useState<string | null>(null);
  if (!inbox || !sessionId) return null;
  const asked = openQuestions(inbox.items, sessionId);
  if (asked.length === 0) return null;
  return (
    <section
      aria-label="Questions from this session"
      className={cn("mx-auto w-full px-6 pb-2", CHAT_COLUMN_WIDTH)}
    >
      <ul className="flex flex-col rounded-xl border border-border bg-card">
        {asked.map((item) => {
          const open = openId === item.id;
          return (
            <li key={item.id} className="border-border not-first:border-t">
              <button
                type="button"
                aria-expanded={open}
                onClick={() => setOpenId(open ? null : item.id)}
                className="flex w-full cursor-pointer items-center gap-2 px-3 py-2 text-left text-ui"
              >
                <CircleHelpIcon aria-hidden className="size-4 shrink-0 text-status-yellow" />
                <span className="min-w-0 flex-1 truncate font-medium">{item.title}</span>
                <span className="shrink-0 text-sm text-muted-foreground max-sm:sr-only">
                  Waiting for your answer
                </span>
                <ChevronDownIcon
                  aria-hidden
                  className={cn("size-4 shrink-0 transition-transform", open && "rotate-180")}
                />
              </button>
              {open && (
                <div className="flex max-h-[45vh] flex-col gap-3 overflow-auto px-3 pb-3">
                  <FilePathAwareMessageResponse>{item.bodyMd}</FilePathAwareMessageResponse>
                  <DecisionForm item={item} sessionTitle="this session" answer={inbox.answer} />
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** Notifies once for each question that arrives while the app is open, except where it shows. */
export function InboxQuestionNotifier(): null {
  const inbox = useOptionalInboxItems();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const known = useRef<ReadonlySet<string> | null>(null);
  useEffect(() => {
    if (!inbox?.enabled || inbox.isLoading) return;
    const asked = openQuestions(inbox.items);
    const before = known.current;
    known.current = new Set([...(before ?? []), ...asked.map(({ id }) => id)]);
    if (before === null) return;
    for (const item of asked) {
      const shown = ["/inbox", `/c/${item.sourceSessionId}`].some((path) =>
        pathname.endsWith(path),
      );
      if (before.has(item.id) || (shown && document.hasFocus())) continue;
      if (isSessionMuted({ id: item.sourceSessionId })) continue;
      showNotification({
        title: item.title,
        body: "An agent is waiting for your answer.",
        tag: `omnigent:question:${item.id}`,
        onClick: () => navigate("/inbox"),
        navigatePath: "/inbox",
      });
    }
  }, [inbox, navigate, pathname]);
  return null;
}
