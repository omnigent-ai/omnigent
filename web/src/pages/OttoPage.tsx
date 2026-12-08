// /otto: the person's chat with Otto, in the normal session chat, beside Needs you, the
// short list of what they have to act on. On a phone, Needs you opens as a bottom sheet
// from a pill above the chat.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronUpIcon, HistoryIcon } from "lucide-react";

import { FullSessionChat } from "@/components/chat/FullSessionChat";
import { OttoIcon } from "@/components/icons/OttoIcon";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useAppWindowFocused } from "@/lib/windowFocus";
import { ActivityDrawer } from "@/otto/ActivityDrawer";
import { NeedsYouList, NeedsYouPanel } from "@/otto/NeedsYouPanel";
import { OttoAlertsBlockedNote } from "@/otto/OttoNotificationSettings";
import type { ConversationItem } from "@/lib/conversationItems";
import { getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import { OttoChatHeader, OttoGreeting } from "@/otto/OttoChatView";
import { markOttoOpened } from "@/otto/ottoApi";
import {
  useMarkOttoSeen,
  useOpenOtto,
  useOttoItems,
  useOttoStatus,
  useSendToOtto,
} from "@/otto/ottoQueries";
import { toOttoChatEntries } from "@/otto/ottoChat";
import { useOttoPresentation } from "@/otto/ottoSessionPresentation";
import { promptIdFromHash, useOttoPromptFocus } from "@/otto/useOttoPromptFocus";
import { useLocation } from "@/lib/routing";

export const OTTO_OFFLINE_TITLE = "Otto can't reach its computer.";

function needsYouPillLabel(count: number): string {
  return count === 0 ? "Nothing needs you" : count === 1 ? "1 needs you" : `${count} need you`;
}

function OfflineBanner({ reason, onRetry }: { reason: string | null; onRetry: () => void }) {
  return (
    <div
      role="status"
      className="mx-4 flex flex-wrap items-center gap-2 rounded-xl bg-status-yellow/12 px-3 py-2 text-sm md:mx-6"
      data-testid="otto-offline"
    >
      <span className="font-medium">{OTTO_OFFLINE_TITLE}</span>
      <span className="text-muted-foreground">
        {reason ?? "Needs you still works, and I'll read your messages when I'm back."}
      </span>
      <Button size="xs" variant="outline" className="ml-auto" onClick={onRetry}>
        Retry
      </Button>
    </div>
  );
}

/** Text for the polite live region: Otto's newest message, only when it arrives after the
 * conversation first loaded, so opening the page doesn't read out old messages. */
function useNewestOttoAnnouncement(
  entries: ReturnType<typeof toOttoChatEntries>,
  loaded: boolean,
): string {
  const newest = [...entries].reverse().find((entry) => entry.kind === "otto");
  const firstSeen = useRef<string | null | undefined>(undefined);
  if (!loaded) return "";
  if (firstSeen.current === undefined) firstSeen.current = newest?.id ?? null;
  if (!newest || newest.kind !== "otto" || newest.id === firstSeen.current) return "";
  return newest.text;
}

const EMPTY_ITEMS: ConversationItem[] = [];

export function OttoPage() {
  const opened = useOpenOtto();
  const status = useOttoStatus();
  const sessionId = status.data?.sessionId ?? null;
  const items = useOttoItems(status.data);
  const send = useSendToOtto(sessionId);
  const isMobile = useIsMobileViewport();
  const [sheetOpen, setSheetOpen] = useState(false);
  const [chat, setChat] = useState<HTMLDivElement | null>(null);
  useOttoPromptFocus(chat);
  const location = useLocation();
  // A Review link from the phone's Needs-you sheet closes it, so the prompt shows.
  useEffect(() => {
    if (promptIdFromHash(location.hash) !== null) setSheetOpen(false);
  }, [location.hash, location.key]);
  const [activity, setActivity] = useState<{ open: boolean; counterpart: string | null }>({
    open: false,
    counterpart: null,
  });
  const openActivity = useCallback(
    (counterpart: string | null) => setActivity({ open: true, counterpart }),
    [],
  );
  const entries = useMemo(() => toOttoChatEntries(items.data ?? []), [items.data]);
  const announcement = useNewestOttoAnnouncement(entries, items.isSuccess);
  const { mutate: markSeen } = useMarkOttoSeen();
  const newestItemId = items.data?.at(-1)?.id ?? null;
  const unread = status.data?.unread === true;
  const focused = useAppWindowFocused();

  // Viewing the chat clears Otto's unread dot, but only in the window the person is looking at.
  useEffect(() => {
    if (focused && unread && newestItemId !== null) markSeen(newestItemId);
  }, [focused, unread, newestItemId, markSeen]);

  // Counts the visit for Otto's metrics.
  useEffect(() => {
    void markOttoOpened();
  }, []);

  // A starter chip that finishes a message puts its start in the composer.
  const startDraft = useCallback(
    (text: string) => {
      if (sessionId === null) return;
      setSessionDraft(sessionId, { ...getSessionDraft(sessionId), text, files: [] });
    },
    [sessionId],
  );
  const sendStarter = send.mutate;
  const needsYouCount = status.data?.needsYouCount ?? 0;
  const starting = status.data?.state === "starting" || status.data?.state === "not_started";
  const greeting = useMemo(
    () =>
      status.data?.firstRun ? (
        <OttoGreeting
          needsYouCount={needsYouCount}
          starting={starting}
          onSend={(text) => sendStarter({ text })}
          onDraft={startDraft}
        />
      ) : null,
    [status.data?.firstRun, needsYouCount, starting, sendStarter, startDraft],
  );
  const presentation = useOttoPresentation({
    items: items.data ?? EMPTY_ITEMS,
    greeting,
    onOpenThread: openActivity,
    sessionId,
    working: status.data?.state === "working" || starting,
  });

  if (status.isPending || (opened.isPending && status.data?.state === "not_started")) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-ui text-muted-foreground">
        <OttoIcon className="otto-working size-6" aria-hidden />
        <span aria-busy="true">Loading Otto…</span>
      </div>
    );
  }
  if (status.isError || opened.isError) {
    return (
      <div role="alert" className="flex h-full flex-col items-center justify-center gap-2 text-ui">
        <OttoIcon className="size-8" aria-hidden />
        <span>Otto couldn't load.</span>
        <Button
          size="sm"
          variant="outline"
          onClick={() => void (opened.isError ? opened.refetch() : status.refetch())}
        >
          Try again
        </Button>
      </div>
    );
  }

  const { state, offlineReason } = status.data;
  const working = state === "working" || starting;

  return (
    <div className="flex h-full min-h-0" data-testid="otto-page">
      <section aria-label="Chat with Otto" className="flex min-w-0 flex-1 flex-col">
        {/* Otto's avatar is centred over the chat, as a session's agent is; this row keeps Activity. */}
        <header className="flex items-center justify-end px-4 pt-3 md:px-6">
          <h1 className="sr-only">Otto</h1>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => openActivity(null)}
            data-testid="otto-activity-button"
          >
            <HistoryIcon aria-hidden className="size-4" />
            Activity
          </Button>
        </header>
        {state === "offline" && (
          <OfflineBanner reason={offlineReason} onRetry={() => void status.refetch()} />
        )}
        <div className="flex flex-col gap-2 px-4 md:px-6">
          <OttoAlertsBlockedNote className="text-sm text-muted-foreground" />
          {isMobile && (
            <Button
              variant="outline"
              className="justify-between"
              onClick={() => setSheetOpen(true)}
              data-testid="needs-you-pill"
            >
              {needsYouPillLabel(needsYouCount)}
              <ChevronUpIcon aria-hidden className="size-4" />
            </Button>
          )}
          {send.isError && (
            <p role="alert" className="text-sm text-destructive">
              That message wasn't sent. Try again.
            </p>
          )}
        </div>
        <div ref={setChat} className="flex min-h-0 flex-1 flex-col" data-testid="otto-chat">
          {sessionId === null ? (
            <OttoChatHeader working={working}>{greeting}</OttoChatHeader>
          ) : (
            <FullSessionChat
              sessionId={sessionId}
              sessionComposer
              evenComposerPadding
              presentation={presentation}
              workspaceDetails={false}
              hostReadOnly
              column
            />
          )}
        </div>
        <div aria-live="polite" className="sr-only" data-testid="otto-announcer">
          {announcement}
        </div>
      </section>
      <ActivityDrawer
        open={activity.open}
        onOpenChange={(open) => setActivity((current) => ({ ...current, open }))}
        focusCounterpart={activity.counterpart}
      />
      {isMobile ? (
        <Dialog open={sheetOpen} onOpenChange={setSheetOpen}>
          <DialogContent
            className="top-auto bottom-0 left-0 max-h-[80vh] max-w-none translate-x-0 translate-y-0 overflow-y-auto rounded-t-[30px] rounded-b-none px-2 sm:max-w-none"
            data-testid="needs-you-sheet"
            aria-describedby={undefined}
          >
            <DialogTitle className="px-3">Needs you</DialogTitle>
            <NeedsYouList />
          </DialogContent>
        </Dialog>
      ) : (
        <NeedsYouPanel count={needsYouCount} />
      )}
    </div>
  );
}
