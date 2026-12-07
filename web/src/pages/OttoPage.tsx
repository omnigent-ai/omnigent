// /otto: the person's chat with Otto beside Needs you, the short list of what they
// have to act on. On a phone, Needs you opens as a bottom sheet from a pill above the
// composer.
import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronUpIcon, HistoryIcon } from "lucide-react";

import { OttoIcon } from "@/components/icons/OttoIcon";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { cn } from "@/lib/utils";
import { useAppWindowFocused } from "@/lib/windowFocus";
import { ActivityDrawer } from "@/otto/ActivityDrawer";
import { NeedsYouList, NeedsYouPanel } from "@/otto/NeedsYouPanel";
import { OttoAlertsBlockedNote } from "@/otto/OttoNotificationSettings";
import { OttoChatEntries, OttoGreeting } from "@/otto/OttoChatView";
import { OttoComposer } from "@/otto/OttoComposer";
import { markOttoOpened } from "@/otto/ottoApi";
import { OttoConfirmCard, type OttoPromptAnswer } from "@/otto/OttoConfirmCard";
import type { OttoPrompt } from "@/otto/ottoPrompts";
import {
  useAnswerOttoPrompt,
  useMarkOttoSeen,
  useOpenOtto,
  useOttoItems,
  useOttoPrompts,
  useOttoStatus,
  useSendToOtto,
} from "@/otto/ottoQueries";
import { latestTurnIsPersons, toOttoChatEntries } from "@/otto/ottoChat";
import { OttoTurnStatus } from "@/otto/OttoTurnStatus";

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

/** Text for the live region when an "Ask first" card arrives after the page first loaded. */
function useNewestPromptAnnouncement(prompts: OttoPrompt[] | undefined): string {
  const firstSeen = useRef<Set<string> | undefined>(undefined);
  if (prompts === undefined) return "";
  firstSeen.current ??= new Set(prompts.map((prompt) => prompt.elicitationId));
  const fresh = prompts.findLast((prompt) => !firstSeen.current?.has(prompt.elicitationId));
  return fresh ? `Otto asks you to confirm: ${fresh.title}` : "";
}

export function OttoPage() {
  const opened = useOpenOtto();
  const status = useOttoStatus();
  const sessionId = status.data?.sessionId ?? null;
  const items = useOttoItems(status.data);
  const send = useSendToOtto(sessionId);
  const prompts = useOttoPrompts(status.data);
  const answerMutation = useAnswerOttoPrompt(sessionId);
  const [answers, setAnswers] = useState<Record<string, OttoPromptAnswer>>({});
  const [failedPromptId, setFailedPromptId] = useState<string | null>(null);
  const promptAnnouncement = useNewestPromptAnnouncement(prompts.data);
  const isMobile = useIsMobileViewport();
  const [draft, setDraft] = useState("");
  const [images, setImages] = useState<File[]>([]);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [activity, setActivity] = useState<{ open: boolean; counterpart: string | null }>({
    open: false,
    counterpart: null,
  });
  const openActivity = (counterpart: string | null) => setActivity({ open: true, counterpart });
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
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

  useEffect(() => {
    const scroller = scrollRef.current;
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
  }, [entries.length, prompts.data?.length]);

  const answerPrompt = (elicitationId: string, answer: OttoPromptAnswer) => {
    setFailedPromptId(null);
    answerMutation.mutate(
      { elicitationId, action: answer === "accept" ? "accept" : "decline" },
      {
        onSuccess: () => {
          setAnswers((current) => ({ ...current, [elicitationId]: answer }));
          if (answer === "change") inputRef.current?.focus();
        },
        onError: () => setFailedPromptId(elicitationId),
      },
    );
  };

  const sendText = (text: string, attached: File[] = []) => {
    send.mutate(
      { text, images: attached },
      {
        onSuccess: () => {
          setDraft("");
          if (attached.length) setImages([]);
        },
        // A starter chip sends without the box, so a failed send puts its text there.
        onError: () => setDraft((current) => current || text),
      },
    );
  };
  const startDraft = (text: string) => {
    setDraft(text);
    inputRef.current?.focus();
  };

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

  const { state, needsYouCount, firstRun, offlineReason } = status.data;
  const starting = state === "starting" || state === "not_started";
  const working = state === "working" || starting;
  const showGreeting = firstRun && entries.length === 0;

  return (
    <div className="flex h-full min-h-0" data-testid="otto-page">
      <section aria-label="Chat with Otto" className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center gap-2 px-4 pt-4 pb-2 md:px-6">
          <OttoIcon className={cn("size-6", working && "otto-working")} aria-hidden />
          <h1 className="text-2xl font-normal">Otto</h1>
          <Button
            variant="ghost"
            size="sm"
            className="ml-auto"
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
        <div
          ref={scrollRef}
          className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-3 md:px-6"
          data-testid="otto-chat"
        >
          {showGreeting && (
            <OttoGreeting
              needsYouCount={needsYouCount}
              starting={starting}
              onSend={sendText}
              onDraft={startDraft}
            />
          )}
          {items.isError && (
            <div role="alert" className="flex items-center gap-2 text-sm">
              Couldn't load your conversation.
              <Button size="xs" variant="outline" onClick={() => void items.refetch()}>
                Try again
              </Button>
            </div>
          )}
          <OttoChatEntries entries={entries} onOpenThread={openActivity} />
          {(prompts.data ?? []).map((prompt) => (
            <OttoConfirmCard
              key={prompt.elicitationId}
              prompt={prompt}
              answered={answers[prompt.elicitationId] ?? null}
              busy={
                answerMutation.isPending &&
                answerMutation.variables?.elicitationId === prompt.elicitationId
              }
              failed={failedPromptId === prompt.elicitationId}
              onAnswer={(answer) => answerPrompt(prompt.elicitationId, answer)}
            />
          ))}
          {sessionId !== null && (
            <OttoTurnStatus
              sessionId={sessionId}
              personsTurn={latestTurnIsPersons(items.data ?? [])}
              sending={send.isPending}
              waitingOnCard={(prompts.data ?? []).some(
                (prompt) => answers[prompt.elicitationId] === undefined,
              )}
              errorShown={entries.at(-1)?.kind === "error"}
            />
          )}
          {send.isError && (
            <p role="alert" className="text-sm text-destructive">
              Your message wasn't sent. It's still in the box below, so you can try again.
            </p>
          )}
        </div>
        <div aria-live="polite" className="sr-only" data-testid="otto-announcer">
          {promptAnnouncement || announcement}
        </div>
        <div className="flex flex-col gap-2 px-4 pb-4 md:px-6">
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
          <OttoComposer
            sessionId={sessionId}
            images={images}
            onImagesChange={setImages}
            value={draft}
            onChange={setDraft}
            onSend={sendText}
            sending={send.isPending}
            inputRef={inputRef}
          />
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
