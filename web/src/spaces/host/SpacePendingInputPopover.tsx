import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type RefObject,
  type SyntheticEvent,
} from "react";
import { XIcon } from "lucide-react";

import { PendingApprovalCard, useApprovalVerdicts } from "@/components/approvals/pendingApprovals";
import { Button } from "@/components/ui/button";
import { OWNS_COMMAND_ENTER_ATTRIBUTE } from "@/hooks/useApproveHotkey";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { InboxItem } from "@/lib/inbox";
import { spaceComposerPosition, type SpaceSelectionRect } from "@/lib/spaceComposerDock";
import { cn } from "@/lib/utils";

const WIDTH = 480;
// The cards take no input for this long after they appear or move: the space chooses where the
// popover opens, so it could place an answer under a click the viewer meant for the space.
export const SPACE_PENDING_INPUT_ARM_DELAY_MS = 600;

// Menus and dialogs a card opens render outside the popover; a click there stays in it.
const CARD_LAYERS =
  '[data-radix-popper-content-wrapper], [role="menu"], [role="listbox"], [role="dialog"]';

/**
 * A session's own answer UI, the Inbox's cards for its waiting prompts, over a space beside the
 * element the space named (a sheet along the bottom on a phone). Omnigent takes the answer here,
 * the same way the Inbox does, so the session, the Inbox and the space update together.
 * Escape, a click elsewhere, going back into the space or the close button closes it.
 */
export function SpacePendingInputPopover({
  title,
  items,
  failed = false,
  snapshotVersionKey,
  anchor,
  areaRef,
  onClose,
}: {
  /** The session's name, as the sidebar shows it. */
  title: string;
  /** The session's waiting prompts. */
  items: InboxItem[];
  /** Whether loading them failed. */
  failed?: boolean;
  /** Changes when the snapshots behind `items` refetch. */
  snapshotVersionKey: string;
  /** The element the space named, in the space's area. */
  anchor: SpaceSelectionRect;
  /** The space's area, which the popover stays inside. */
  areaRef: RefObject<HTMLElement | null>;
  onClose: () => void;
}) {
  const isMobile = useIsMobileViewport();
  const { verdictFor, makeSubmit } = useApprovalVerdicts(items, snapshotVersionKey);
  const frameRef = useRef<HTMLDivElement>(null);
  const [area, setArea] = useState({ width: 0, height: 0 });
  const [size, setSize] = useState({ width: WIDTH, height: 0 });
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const [armed, setArmed] = useState(false);

  useLayoutEffect(() => {
    const areaElement = areaRef.current;
    const frame = frameRef.current;
    if (!areaElement || !frame) return undefined;
    const measure = () => {
      setArea({ width: areaElement.clientWidth, height: areaElement.clientHeight });
      setSize({ width: frame.offsetWidth, height: frame.offsetHeight });
    };
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(areaElement);
    observer?.observe(frame);
    return () => observer?.disconnect();
  }, [areaRef]);

  useEffect(() => {
    const closeOutside = (event: PointerEvent) => {
      const clicked = event.target;
      if (clicked instanceof Node && frameRef.current?.contains(clicked)) return;
      if (clicked instanceof Element && clicked.closest(CARD_LAYERS)) return;
      onCloseRef.current();
    };
    const closeOnFrameFocus = () => {
      // The window blurs when focus moves into the space's frame.
      window.setTimeout(() => {
        if (document.activeElement?.tagName === "IFRAME") onCloseRef.current();
      }, 0);
    };
    document.addEventListener("pointerdown", closeOutside, true);
    window.addEventListener("blur", closeOnFrameFocus);
    return () => {
      document.removeEventListener("pointerdown", closeOutside, true);
      window.removeEventListener("blur", closeOnFrameFocus);
    };
  }, []);

  // It takes focus, so Escape closes it from wherever the click that opened it left focus.
  useEffect(() => {
    frameRef.current?.focus({ preventScroll: true });
  }, []);

  const position = spaceComposerPosition(area, anchor, size);
  // Anything that can put a different control under the pointer starts the delay again: the
  // popover moving or resizing (a sheet grows upward), or its cards appearing or changing.
  const arming = [
    isMobile ? "sheet" : `${position.left},${position.top}`,
    `${size.width}x${size.height}`,
    ...items.map(
      (item) =>
        `${item.elicitation.elicitationId}@${item.elicitation.nativeDelivery?.attempt ?? ""}`,
    ),
  ].join("|");
  // The delay needs a quiet interval: a press it holds starts it over, so clicking on and on
  // (as a lure in the space might ask) never reaches a control.
  const armTimerRef = useRef<number | undefined>(undefined);
  const holdOff = useCallback(() => {
    setArmed(false);
    window.clearTimeout(armTimerRef.current);
    armTimerRef.current = window.setTimeout(() => setArmed(true), SPACE_PENDING_INPUT_ARM_DELAY_MS);
  }, []);
  useEffect(() => {
    holdOff();
    return () => window.clearTimeout(armTimerRef.current);
  }, [arming, holdOff]);
  const holdUntilArmed = (event: SyntheticEvent) => {
    if (armed) return;
    event.preventDefault();
    event.stopPropagation();
    holdOff();
  };
  // Keys that press a control; typing into a text field (which can resize the popover) goes on.
  const holdKeysUntilArmed = (event: KeyboardEvent) => {
    const target = event.target;
    const typing =
      target instanceof HTMLElement &&
      (target.isContentEditable || target.tagName === "TEXTAREA" || target.tagName === "INPUT");
    if (!typing && (event.key === "Enter" || event.key === " ")) holdUntilArmed(event);
  };
  return (
    <div
      ref={frameRef}
      role="dialog"
      tabIndex={-1}
      // The shell's Cmd/Ctrl+Enter would answer the open chat's prompt, past the cards' delay.
      {...{ [OWNS_COMMAND_ENTER_ATTRIBUTE]: "" }}
      aria-label={`Answer ${title}`}
      data-testid="space-pending-input-popover"
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented) return;
        event.preventDefault();
        onClose();
      }}
      style={
        isMobile
          ? undefined
          : {
              left: position.left,
              top: position.top,
              width: Math.min(WIDTH, Math.max(area.width - 16, 0)),
              maxHeight: Math.max(area.height - 16, 0),
            }
      }
      className={cn(
        "z-30 flex flex-col overflow-y-auto rounded-xl border border-border bg-background shadow-lg outline-none",
        isMobile
          ? "fixed inset-x-0 bottom-0 max-h-[80vh] rounded-b-none border-x-0 border-b-0"
          : "absolute",
      )}
    >
      <div className="flex items-center gap-2 px-3 pt-2 text-sm text-muted-foreground">
        <span className="min-w-0 flex-1 truncate">{title}</span>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Close"
          title="Close"
          componentId="spaces.pending_input_popover.close"
          onClick={onClose}
        >
          <XIcon className="size-3.5" />
        </Button>
      </div>
      <div
        data-testid="space-pending-input-cards"
        data-armed={armed ? "" : undefined}
        aria-busy={!armed}
        onPointerDownCapture={holdUntilArmed}
        onPointerUpCapture={holdUntilArmed}
        onMouseDownCapture={holdUntilArmed}
        onClickCapture={holdUntilArmed}
        onKeyDownCapture={holdKeysUntilArmed}
        className={cn("flex flex-col gap-3 p-3 transition-opacity", !armed && "opacity-60")}
      >
        {items.length === 0 ? (
          failed ? (
            <p role="alert" className="text-sm text-destructive">
              Couldn’t load what this session is waiting for. Open the session to answer it.
            </p>
          ) : (
            <p className="text-sm text-muted-foreground">Loading…</p>
          )
        ) : (
          items.map((item) => (
            <PendingApprovalCard
              key={item.elicitation.elicitationId}
              item={item}
              verdict={verdictFor(item)}
              onSubmit={makeSubmit(item)}
            />
          ))
        )}
      </div>
    </div>
  );
}
