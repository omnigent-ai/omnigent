import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { ChevronDownIcon, Minimize2Icon, PencilLineIcon } from "lucide-react";
import { computeIsWorking } from "@/components/chat/chatBubbleParts";
import {
  SessionDraftComposer,
  type ComposerDelivery,
  type ComposerSubmission,
} from "@/components/chat/SideChatPane";
import { Button } from "@/components/ui/button";
import { useCanEdit } from "@/hooks/usePermissions";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { useSharedSessionDraft } from "@/grid/sharedSessionDraft";
import { exitGadgetRailFullScreen, useGadgetRailRequest } from "@/lib/gadgetRailTabs";
import { appendReplyDraft, appendReplyQuote } from "@/lib/replyDraft";
import { getSessionDraft, setSessionMentions } from "@/lib/sessionDrafts";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { cn } from "@/lib/utils";
import { queuedMessageWithdrawn, useChatStore, type PendingUserMessage } from "@/store/chatStore";
import type { Gadget } from "../api/gadgetApi";
import {
  closeGadgetReplyDock,
  gadgetReplyComposerKey,
  setGadgetReplyDockExpanded,
  takeGadgetReplyQuotes,
  useGadgetReplyDock,
  type GadgetReplyTarget,
} from "./gadgetReplyDock";

type GadgetInfo = Pick<Gadget, "id" | "name">;

/**
 * Whether the viewer can write in `sessionId`: they may edit it, and it isn't one the session
 * page shows read-only (a closed sub-agent, a Claude Code sub-agent).
 */
function useCanWriteSession(sessionId: string): boolean {
  const canEdit = useCanEdit(sessionId);
  const { session } = useSession(sessionId);
  return canEdit && readOnlyReasonForSessionLabels(session, null) === null;
}

/**
 * Reports whether the viewer can write in `sessionId`, the session a gadget fills the screen over,
 * so Reply knows whether its dock applies there.
 */
export function ReportCanEditSession({
  sessionId,
  onChange,
}: {
  sessionId: string;
  onChange: (canWrite: boolean) => void;
}) {
  const canWrite = useCanWriteSession(sessionId);
  useEffect(() => onChange(canWrite), [canWrite, onChange]);
  return null;
}

/** Adds the quotes Reply queued to the composer entry `key`, once that entry shows them. */
function useQueuedQuotes(key: string): void {
  const queued = useGadgetReplyDock((state) => state.queued.length);
  useEffect(() => {
    if (queued === 0) return;
    const quotes = takeGadgetReplyQuotes();
    if (quotes.length === 0) return;
    useChatStore.getState().updateSideChatComposer(key, (current) => {
      let next = { ...current, autoFocus: true };
      for (const quote of quotes) next = { ...next, ...appendReplyQuote(next, quote) };
      return next;
    });
  }, [queued, key]);
}

/**
 * The dock over a gadget filling the screen over a session, for Reply from a selection in it: that
 * session's composer, with no pickers, editing its own draft. It shows after the first Reply and
 * folds into a pill while the viewer is back in the gadget. `railSessionId` is the session this
 * frame sits beside, if any.
 */
export function GadgetReplyDock({
  app,
  railSessionId,
}: {
  app: GadgetInfo;
  railSessionId: string | undefined;
}) {
  const dockGadgetId = useGadgetReplyDock((state) => state.gadgetId);
  const target = useGadgetReplyDock((state) => state.target);
  const fullScreen = useGadgetRailRequest((state) => state.fullScreenGadgetId === app.id);
  const ours =
    railSessionId !== undefined &&
    dockGadgetId === app.id &&
    target !== null &&
    target.sessionId === railSessionId;
  // Leaving full screen any way closes the dock; its draft is the session's, so nothing moves.
  useEffect(() => {
    if (ours && !fullScreen) closeGadgetReplyDock();
  }, [ours, fullScreen]);
  if (!ours || !fullScreen || target === null) return null;
  return <DockFrame target={target} />;
}

const COMPOSER_LAYERS =
  '[data-radix-popper-content-wrapper], [role="menu"], [role="listbox"], [role="dialog"]';

function DockFrame({ target }: { target: GadgetReplyTarget }) {
  const expanded = useGadgetReplyDock((state) => state.expanded);
  const key = gadgetReplyComposerKey(target);
  const quoteCount = useChatStore((state) => state.sideChatComposers[key]?.quotes?.length ?? 0);
  const dockRef = useRef<HTMLDivElement>(null);

  // Back in the gadget (its frame takes focus) or anywhere outside the dock, it folds away.
  useEffect(() => {
    if (!expanded) return;
    const collapseOutside = (event: PointerEvent) => {
      const clicked = event.target;
      if (clicked instanceof Node && dockRef.current?.contains(clicked)) return;
      // The composer's own menus and dialogs open outside the dock.
      if (clicked instanceof Element && clicked.closest(COMPOSER_LAYERS)) return;
      setGadgetReplyDockExpanded(false);
    };
    const collapseOnFrameFocus = () => {
      // The window blurs when focus moves into the gadget's frame.
      window.setTimeout(() => {
        if (document.activeElement?.tagName === "IFRAME") setGadgetReplyDockExpanded(false);
      }, 0);
    };
    document.addEventListener("pointerdown", collapseOutside, true);
    window.addEventListener("blur", collapseOnFrameFocus);
    return () => {
      document.removeEventListener("pointerdown", collapseOutside, true);
      window.removeEventListener("blur", collapseOnFrameFocus);
    };
  }, [expanded]);

  const collapseOnEscape = (event: KeyboardEvent<HTMLDivElement>) => {
    // A menu in the composer (commands, "@") closes on Escape first.
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault();
    event.stopPropagation();
    setGadgetReplyDockExpanded(false);
  };

  const exitFullScreen = () => exitGadgetRailFullScreen(target.sessionId);

  return (
    <div
      className={cn(
        "pointer-events-none absolute inset-x-0 bottom-4 z-20 flex justify-center px-4",
        "max-md:bottom-0 max-md:px-0",
      )}
    >
      <div
        ref={dockRef}
        onKeyDown={collapseOnEscape}
        className="pointer-events-auto w-full max-w-2xl"
        data-testid="gadget-reply-dock"
      >
        {/* Folded, the composer stays mounted so the draft's entry (and its count) stays. */}
        <div
          role="region"
          aria-label="Reply"
          hidden={!expanded}
          className={cn(
            "flex flex-col rounded-xl border border-border bg-background shadow-lg",
            "max-md:rounded-b-none max-md:border-x-0 max-md:border-b-0",
            !expanded && "hidden",
          )}
        >
          <DockHeader sessionId={target.sessionId} onExitFullScreen={exitFullScreen} />
          <SessionDock sessionId={target.sessionId} composerKey={key} />
        </div>
        {!expanded && (
          <div className="flex justify-center max-md:pb-3">
            <Button
              type="button"
              variant="outline"
              componentId="gadgets.reply_dock.expand"
              className="gap-1.5 rounded-full bg-background shadow-md"
              onClick={() => setGadgetReplyDockExpanded(true)}
            >
              <PencilLineIcon className="size-3.5" />
              {draftLabel(quoteCount)}
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}

function draftLabel(quoteCount: number): string {
  if (quoteCount === 0) return "Draft";
  return `Draft · ${quoteCount} ${quoteCount === 1 ? "quote" : "quotes"}`;
}

function DockHeader({
  sessionId,
  onExitFullScreen,
}: {
  sessionId: string;
  onExitFullScreen: () => void;
}) {
  const { session } = useSession(sessionId);
  return (
    <div className="flex items-center gap-2 px-3 pt-2 text-sm text-muted-foreground">
      <span className="min-w-0 flex-1 truncate">
        Reply to <span className="text-foreground">{session?.title || "this session"}</span>
      </span>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        aria-label="Hide reply"
        componentId="gadgets.reply_dock.collapse"
        onClick={() => setGadgetReplyDockExpanded(false)}
      >
        <ChevronDownIcon className="size-3.5" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        aria-label="Exit full screen, keeping the draft"
        title="Exit full screen, keeping the draft"
        componentId="gadgets.reply_dock.exit_full_screen"
        onClick={onExitFullScreen}
      >
        <Minimize2Icon className="size-3.5" />
      </Button>
    </div>
  );
}

type SendStatus = "sending" | "sent" | "queued";

const SEND_STATUS_TEXT: Record<SendStatus, string> = {
  sending: "Sending…",
  sent: "Sent",
  queued: "Queued",
};

interface Submission {
  status: SendStatus;
  draft?: ComposerSubmission;
  /** The session's failed draft when the reply was sent, so only a newer one is this reply's. */
  failedBefore: unknown;
  /** The session's sends in flight and parked uploads then, so the reply's own can be found. */
  pendingBefore: readonly string[];
  parkedBefore: readonly string[];
  /** The reply's own send, once it shows. */
  tempId?: string;
  /** For a queued reply: the session's queue then, and once found, the reply's own entry. */
  queuedBefore?: readonly string[];
  queueId?: string;
}

function ids(key: string): string[] {
  return key === "" ? [] : key.split(" ");
}

/**
 * How the reply sent from the dock is doing, from what the dock can know about that message:
 * Sending… until its post is accepted (attachments upload first), Sent after, or Queued while it
 * waits in the session's queue. It never claims the session answered it; the dock shows the
 * session's own state beside it. A send that fails shows nothing: the composer has the draft again,
 * and a parked attachment failure comes back to the dock with `onUploadFailed`.
 */
function useSendStatus(
  sessionId: string,
  onUploadFailed: (draft: ComposerSubmission | undefined, parked: PendingUserMessage) => void,
): {
  status: SendStatus | null;
  noteSent: (delivery: ComposerDelivery, submitted?: ComposerSubmission) => void;
} {
  const state = useConversationEntryState(sessionId);
  const failed = state.failedSendDraft;
  const pendingKey = state.pendingUserMessages.map((message) => message.tempId).join(" ");
  // Changes when a send in flight is accepted, too.
  const postedKey = state.pendingUserMessages
    .filter((message) => message.posted === true)
    .map((message) => message.tempId)
    .join(" ");
  const parkedKey = state.failedUploads.map((message) => message.tempId).join(" ");
  const queueKey = useChatStore((store) =>
    store.queuedMessages
      .filter((message) => message.conversationId === sessionId)
      .map((message) => message.queueId)
      .join(" "),
  );
  const latest = useRef({ state, onUploadFailed });
  latest.current = { state, onUploadFailed };
  const [sent, setSent] = useState<Submission | null>(null);
  useEffect(() => {
    if (sent === null) return;
    const { pendingUserMessages, failedUploads } = latest.current.state;
    const queued = ids(queueKey);
    if (failed !== null && failed !== sent.failedBefore) {
      setSent(null);
      return;
    }
    if (sent.status === "queued") {
      // The composer queues the reply right after reporting it, in the same update.
      const queueId = sent.queueId ?? queued.find((id) => !sent.queuedBefore?.includes(id));
      if (queueId === undefined) {
        setSent({ ...sent, status: "sent" });
      } else if (queued.includes(queueId)) {
        if (queueId !== sent.queueId) setSent({ ...sent, queueId });
      } else if (queuedMessageWithdrawn(queueId)) {
        // Removed, or edited back into the composer: nothing was sent.
        setSent(null);
      } else {
        // The queue sent it.
        setSent({ ...sent, status: "sent", queueId });
      }
      return;
    }
    if (sent.queueId !== undefined && queued.includes(sent.queueId)) {
      // A queued send that failed comes back to the queue to be retried.
      setSent({ ...sent, status: "queued" });
      return;
    }
    if (sent.status !== "sending") return;
    const parked = failedUploads.find((message) => !sent.parkedBefore.includes(message.tempId));
    if (parked !== undefined) {
      setSent(null);
      latest.current.onUploadFailed(sent.draft, parked);
      return;
    }
    const tempId =
      sent.tempId ??
      pendingUserMessages.find((message) => !sent.pendingBefore.includes(message.tempId))?.tempId;
    if (tempId === undefined) return;
    const own = pendingUserMessages.find((message) => message.tempId === tempId);
    // Accepted, or already committed into the transcript.
    if (own === undefined || own.posted === true) setSent({ ...sent, status: "sent", tempId });
    else if (tempId !== sent.tempId) setSent({ ...sent, tempId });
  }, [sent, failed, pendingKey, postedKey, parkedKey, queueKey]);
  return {
    status: sent?.status ?? null,
    noteSent: (delivery, submitted) => {
      const base = {
        draft: submitted,
        failedBefore: failed,
        pendingBefore: ids(pendingKey),
        parkedBefore: ids(parkedKey),
      };
      if (delivery === "queued") {
        setSent({ ...base, status: "queued", queuedBefore: ids(queueKey) });
      } else {
        // A local command (no draft) has nothing to post.
        setSent({ ...base, status: submitted === undefined ? "sent" : "sending" });
      }
    },
  };
}

/**
 * Puts `draft` back in the dock's composer entry `key` before anything typed since, with its tags.
 */
function giveDraftBack(sessionId: string, key: string, draft: ComposerSubmission): void {
  useChatStore.getState().updateSideChatComposer(key, (current) => {
    const merged = appendReplyDraft(
      { quotes: draft.quotes, text: draft.text },
      { quotes: current.quotes ?? [], text: current.text },
    );
    return { ...current, ...merged, files: [...draft.files, ...current.files], autoFocus: true };
  });
  if (draft.mentions) {
    const now = getSessionDraft(sessionId)?.mentions;
    setSessionMentions(sessionId, {
      files: uniqueByToken([...draft.mentions.files, ...(now?.files ?? [])]),
      sessions: uniqueByToken([...draft.mentions.sessions, ...(now?.sessions ?? [])]),
    });
  }
}

function uniqueByToken<T extends { token?: string }>(items: T[]): T[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    if (item.token === undefined) return true;
    if (seen.has(item.token)) return false;
    seen.add(item.token);
    return true;
  });
}

/** The dock for the session behind the gadget: that session's own draft, sent there. */
function SessionDock({ sessionId, composerKey }: { sessionId: string; composerKey: string }) {
  useSharedSessionDraft(sessionId, composerKey);
  useQueuedQuotes(composerKey);
  const canWrite = useCanWriteSession(sessionId);
  const working = computeIsWorking(useConversationEntryState(sessionId).sessionStatus);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const { status, noteSent } = useSendStatus(sessionId, (draft, parked) => {
    // The dock owns the failed send: its draft comes back here, and the parked copy goes, so
    // the transcript can't send it a second time.
    if (draft) giveDraftBack(sessionId, composerKey, draft);
    parked.uploadFailure?.remove();
    setUploadError(parked.uploadFailure?.message ?? "An attachment didn’t upload.");
  });
  return (
    <>
      {uploadError !== null && (
        <p role="alert" className="mx-3 mt-2 text-sm text-destructive">
          Couldn’t send: {uploadError} Your reply is back here to send again.
        </p>
      )}
      <div className="px-1 pb-1">
        {canWrite ? (
          <SessionDraftComposer
            sessionId={sessionId}
            composerKey={composerKey}
            placeholder="Reply about this gadget..."
            onSend={(delivery, submitted) => {
              setUploadError(null);
              noteSent(delivery, submitted);
            }}
          />
        ) : (
          <p className="px-2 py-2 text-sm text-muted-foreground">
            This session can’t take replies now. Your draft stays with it.
          </p>
        )}
      </div>
      {status !== null && (
        <div
          role="status"
          className="flex items-center gap-2 px-3 pb-2 text-xs text-muted-foreground"
        >
          <span>{SEND_STATUS_TEXT[status]}</span>
          {working && <span>· Session working…</span>}
          <Button
            type="button"
            variant="link"
            size="xs"
            className="h-auto p-0 text-xs"
            componentId="gadgets.reply_dock.open_session"
            onClick={() => exitGadgetRailFullScreen(sessionId)}
          >
            Open session ↗
          </Button>
        </div>
      )}
    </>
  );
}
