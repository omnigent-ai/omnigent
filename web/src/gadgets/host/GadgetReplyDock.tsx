import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { ChevronDownIcon, Minimize2Icon, PencilLineIcon } from "lucide-react";
import { toast } from "sonner";
import { computeIsTurnActive } from "@/components/chat/chatBubbleParts";
import { SessionDraftComposer, StartSessionComposer } from "@/components/chat/SideChatPane";
import { Button } from "@/components/ui/button";
import { useCanEdit } from "@/hooks/usePermissions";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { useSharedSessionDraft } from "@/grid/sharedSessionDraft";
import { exitGadgetRailFullScreen, useGadgetRailRequest } from "@/lib/gadgetRailTabs";
import { appendReplyQuote, serializeReplyDraft } from "@/lib/replyDraft";
import { cn } from "@/lib/utils";
import { EMPTY_SIDE_CHAT_COMPOSER, useChatStore } from "@/store/chatStore";
import type { Gadget } from "../api/gadgetApi";
import {
  closeGadgetReplyDock,
  gadgetReplyComposerKey,
  setGadgetReplyDockExpanded,
  takeGadgetReplyQuotes,
  useGadgetReplyDock,
  type GadgetReplyTarget,
} from "./gadgetReplyDock";
import { gadgetBoardNewSessionUrl } from "./gadgetPages";
import {
  composeGadgetSessionPrompt,
  markGadgetSessionPending,
  openGadgetSession,
  type GadgetNavigate,
} from "./gadgetSession";

type GadgetInfo = Pick<Gadget, "id" | "name" | "permissions">;

/**
 * Reports whether the viewer can write in `sessionId`, the session a gadget fills the screen over,
 * so Reply knows whether its dock applies there.
 */
export function ReportCanEditSession({
  sessionId,
  onChange,
}: {
  sessionId: string;
  onChange: (canEdit: boolean) => void;
}) {
  const canEdit = useCanEdit(sessionId);
  useEffect(() => onChange(canEdit), [canEdit, onChange]);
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
 * The dock over a gadget filling the screen, for Reply from a selection in it: the composer of the
 * session behind the gadget (or one that starts the viewer's gadget session), with no pickers. It
 * shows after the first Reply and folds into a pill while the viewer is back in the gadget.
 * `railSessionId` is the session this frame sits beside, if any.
 */
export function GadgetReplyDock({
  app,
  railSessionId,
  navigate,
}: {
  app: GadgetInfo;
  railSessionId: string | undefined;
  navigate: GadgetNavigate;
}) {
  const dockGadgetId = useGadgetReplyDock((state) => state.gadgetId);
  const target = useGadgetReplyDock((state) => state.target);
  const fullScreen = useGadgetRailRequest((state) =>
    railSessionId !== undefined ? state.fullScreenGadgetId === app.id : state.newSessionMaximized,
  );
  const ours =
    dockGadgetId === app.id &&
    target !== null &&
    (target.kind === "session" ? target.sessionId === railSessionId : railSessionId === undefined);
  // Leaving full screen any way closes the dock. Its draft stays with its session, or, with no
  // session yet, moves into New session, which shows once the gadget leaves full screen.
  useEffect(() => {
    if (!ours || fullScreen) return;
    if (target?.kind === "start") moveStartDraftToNewSession(app, navigate);
    closeGadgetReplyDock();
  }, [ours, fullScreen, target, app, navigate]);
  if (!ours || !fullScreen || target === null) return null;
  return <DockFrame app={app} target={target} navigate={navigate} />;
}

const COMPOSER_LAYERS =
  '[data-radix-popper-content-wrapper], [role="menu"], [role="listbox"], [role="dialog"]';

function DockFrame({
  app,
  target,
  navigate,
}: {
  app: GadgetInfo;
  target: GadgetReplyTarget;
  navigate: GadgetNavigate;
}) {
  const expanded = useGadgetReplyDock((state) => state.expanded);
  const key = gadgetReplyComposerKey(app.id, target);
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

  const exitFullScreen = () =>
    exitGadgetRailFullScreen(target.kind === "session" ? target.sessionId : null);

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
          <DockHeader app={app} target={target} onExitFullScreen={exitFullScreen} />
          {target.kind === "session" ? (
            <SessionDock sessionId={target.sessionId} composerKey={key} />
          ) : (
            <StartDock app={app} composerKey={key} navigate={navigate} />
          )}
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

/**
 * The text, quotes included, of the dock draft that would start `gadgetId`'s gadget session,
 * cleared from the dock; empty when there is none.
 */
export function takeGadgetStartDraft(gadgetId: string): string {
  const key = gadgetReplyComposerKey(gadgetId, { kind: "start" });
  const composer = useChatStore.getState().sideChatComposers[key] ?? EMPTY_SIDE_CHAT_COMPOSER;
  useChatStore.getState().clearSideChatComposer(key);
  return serializeReplyDraft({ quotes: composer.quotes ?? [], text: composer.text }).trim();
}

/** Puts the dock's start draft in New session beside the gadget, after the coordinator note. */
function moveStartDraftToNewSession(app: GadgetInfo, navigate: GadgetNavigate): void {
  const draft = takeGadgetStartDraft(app.id);
  if (draft === "") return;
  markGadgetSessionPending(app.id);
  navigate(gadgetBoardNewSessionUrl(app.id, `${composeGadgetSessionPrompt(app)}\n\n${draft}`));
}

function DockHeader({
  app,
  target,
  onExitFullScreen,
}: {
  app: GadgetInfo;
  target: GadgetReplyTarget;
  onExitFullScreen: () => void;
}) {
  return (
    <div className="flex items-center gap-2 px-3 pt-2 text-sm text-muted-foreground">
      <span className="min-w-0 flex-1 truncate">
        {target.kind === "session" ? (
          <SessionTitle sessionId={target.sessionId} />
        ) : (
          <>Starts your gadget session for {app.name}</>
        )}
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

function SessionTitle({ sessionId }: { sessionId: string }): ReactNode {
  const { session } = useSession(sessionId);
  return (
    <>
      Reply to <span className="text-foreground">{session?.title || "this session"}</span>
    </>
  );
}

type SendStatus = "sent" | "working" | "replied";

function joinDraftText(first: string, second: string): string {
  return [first, second].filter((part) => part !== "").join("\n\n");
}

/** The dock for the session behind the gadget: that session's own draft, sent there. */
function SessionDock({ sessionId, composerKey }: { sessionId: string; composerKey: string }) {
  useSharedSessionDraft(sessionId, composerKey);
  useQueuedQuotes(composerKey);
  const state = useConversationEntryState(sessionId);
  const active = computeIsTurnActive(state.sessionStatus, state.status === "streaming");
  const [status, setStatus] = useState<SendStatus | null>(null);
  useEffect(() => {
    if (status === "sent" && active) setStatus("working");
    else if (status === "working" && !active) setStatus("replied");
  }, [status, active]);
  return (
    <>
      <div className="px-1 pb-1">
        <SessionDraftComposer
          sessionId={sessionId}
          composerKey={composerKey}
          placeholder="Reply about this gadget..."
          onSend={() => setStatus("sent")}
        />
      </div>
      {status !== null && (
        <div
          role="status"
          className="flex items-center gap-2 px-3 pb-2 text-xs text-muted-foreground"
        >
          <span>{status === "sent" ? "Sent" : status === "working" ? "Working…" : "Replied"}</span>
          <Button
            type="button"
            variant="link"
            size="xs"
            className="h-auto p-0 text-xs"
            componentId="gadgets.reply_dock.open_session"
            onClick={() => exitGadgetRailFullScreen(sessionId)}
          >
            Open session
          </Button>
        </div>
      )}
    </>
  );
}

/** The dock with no session yet: sending starts the viewer's gadget session with the message. */
function StartDock({
  app,
  composerKey,
  navigate,
}: {
  app: GadgetInfo;
  composerKey: string;
  navigate: GadgetNavigate;
}) {
  useQueuedQuotes(composerKey);
  const [starting, setStarting] = useState(false);
  const start = async (text: string) => {
    // The sent draft leaves the dock first, so a Reply while the session starts begins a new
    // one, and leaving full screen meanwhile has nothing to move twice.
    const store = useChatStore.getState();
    const sent = store.sideChatComposers[composerKey];
    store.clearSideChatComposer(composerKey);
    setStarting(true);
    try {
      // New session beside the gadget takes the message, and its Create session menu starts it.
      await openGadgetSession(app, text, navigate, { deliver: true });
      if (!useChatStore.getState().sideChatComposers[composerKey]) closeGadgetReplyDock();
    } catch (error) {
      // Put the unsent draft back, before anything added since.
      if (sent) {
        useChatStore.getState().updateSideChatComposer(composerKey, (later) => {
          const [next, ...rest] = later.quotes ?? [];
          if (!next) return { ...sent, text: joinDraftText(sent.text, later.text) };
          return {
            ...sent,
            quotes: [
              ...(sent.quotes ?? []),
              { ...next, before: joinDraftText(sent.text, next.before) },
              ...rest,
            ],
            text: later.text,
          };
        });
      }
      toast.error(
        `Couldn't start your gadget session: ${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setStarting(false);
    }
  };
  return (
    <div className="px-1 pb-1">
      <StartSessionComposer
        composerKey={composerKey}
        placeholder="Reply about this gadget..."
        starting={starting}
        onStart={start}
      />
    </div>
  );
}
