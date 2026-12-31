import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type MouseEvent,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from "react";
import { XIcon } from "lucide-react";

import { PendingApprovalCard, useApprovalVerdicts } from "@/components/approvals/pendingApprovals";
import { Button } from "@/components/ui/button";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import { OWNS_COMMAND_ENTER_ATTRIBUTE } from "@/hooks/useApproveHotkey";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { InboxItem } from "@/lib/inbox";
import { spaceComposerPosition, type SpaceSelectionRect } from "@/lib/spaceComposerDock";
import { cn } from "@/lib/utils";

const WIDTH = 480;
// The space chooses where the popover opens, so it could place an answer under a click the viewer
// meant for the space. A pointer press reaches a control only when the popover hasn't changed for
// this long: no DOM change, resize, move or held press since it was armed. The popover shows this
// wait as "Ready in a moment". A rejected press restarts it, so a stream of clicks never answers.
export const SPACE_PENDING_INPUT_ARM_DELAY_MS = 250;

// What a press can activate inside the cards.
const CONTROLS =
  'button, a, label, input, select, textarea, [role="button"], [role="radio"], [role="checkbox"], [role="option"]';

function controlOf(target: EventTarget | null): Element | null {
  return target instanceof Element ? target.closest(CONTROLS) : null;
}

// A press on a label's text is pressed on the label, but its click is passed on to the input
// inside it, so that click counts for the label's press too.
function pressesControl(control: Element, target: EventTarget | null): boolean {
  if (controlOf(target) === control) return true;
  return control instanceof HTMLLabelElement && target instanceof Node && control.contains(target);
}

// Menus and dialogs a card opens render outside the popover; a click there stays in it.
const CARD_LAYERS =
  '[data-radix-popper-content-wrapper], [role="menu"], [role="listbox"], [role="dialog"]';

/** Host-owned approval UI for a space's pending session, beside the element the space named. */
export function SpacePendingInputPopover({
  spaceName,
  title,
  items,
  failed = false,
  snapshotVersionKey,
  anchor,
  areaRef,
  onClose,
}: {
  /** The space that asked, named first so the viewer knows what needs them. */
  spaceName: string;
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
  /** Closes the popover; `returnFocus` says whether focus should go back to the space's element. */
  onClose: (returnFocus: boolean) => void;
}) {
  const holdsFocusRef = useRef(false);
  const isMobile = useIsMobileViewport();
  // On iOS the docked keyboard covers the sheet's bottom, so the sheet sits above it.
  const keyboardInset = useIOSNativeKeyboardInset(isMobile);
  const { verdictFor, failureFor, makeSubmit } = useApprovalVerdicts(items, snapshotVersionKey);
  const frameRef = useRef<HTMLDivElement>(null);
  const cardsRef = useRef<HTMLDivElement>(null);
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
      // A click elsewhere keeps focus where the viewer put it.
      holdsFocusRef.current = false;
      onCloseRef.current(false);
    };
    const closeOnFrameFocus = () => {
      // The window blurs when focus moves into the space's frame.
      window.setTimeout(() => {
        if (document.activeElement?.tagName === "IFRAME") onCloseRef.current(false);
      }, 0);
    };
    const trackFocus = (event: FocusEvent) => {
      if (event.target instanceof Node && !frameRef.current?.contains(event.target)) {
        holdsFocusRef.current = false;
      }
    };
    document.addEventListener("pointerdown", closeOutside, true);
    document.addEventListener("focusin", trackFocus, true);
    window.addEventListener("blur", closeOnFrameFocus);
    return () => {
      document.removeEventListener("pointerdown", closeOutside, true);
      document.removeEventListener("focusin", trackFocus, true);
      window.removeEventListener("blur", closeOnFrameFocus);
    };
  }, [holdsFocusRef]);

  // Focus inside the popover is lost when an answer removes it. Place it on the space's frame
  // container (not the iframe itself) so Tab enters the space without granting gesture eligibility.
  useEffect(
    () => () => {
      const active = document.activeElement;
      const stillOwnsFocus =
        holdsFocusRef.current &&
        (active === null ||
          active === document.body ||
          active === document.documentElement ||
          frameRef.current?.contains(active) === true);
      if (stillOwnsFocus) {
        areaRef.current?.focus({ preventScroll: true });
      }
    },
    [areaRef, holdsFocusRef],
  );

  // It takes focus, so Escape closes it from wherever the click that opened it left focus.
  useEffect(() => {
    frameRef.current?.focus({ preventScroll: true });
  }, []);

  const position = spaceComposerPosition(area, anchor, size);
  // Arming: any change inside the popover (DOM, size or position) starts the quiet interval over.
  const changedAtRef = useRef(Date.now());
  const armTimerRef = useRef<number | undefined>(undefined);
  const rearm = useCallback(() => {
    changedAtRef.current = Date.now();
    setArmed(false);
    window.clearTimeout(armTimerRef.current);
    armTimerRef.current = window.setTimeout(() => setArmed(true), SPACE_PENDING_INPUT_ARM_DELAY_MS);
  }, []);
  const quiet = () => Date.now() - changedAtRef.current >= SPACE_PENDING_INPUT_ARM_DELAY_MS;
  useLayoutEffect(() => {
    const frame = frameRef.current;
    if (!frame) return undefined;
    // The cards' own armed marker is the one change that doesn't count.
    const mutations =
      typeof MutationObserver === "undefined"
        ? null
        : new MutationObserver((records) => {
            const seen = new Map<Node, Set<string>>();
            if (
              records.some((record) => {
                if (record.type !== "attributes") return true;
                if (record.target === cardsRef.current) return false;
                // Compare the first value: an attribute may be rewritten and restored in one batch.
                const key = JSON.stringify([record.attributeNamespace, record.attributeName]);
                const attributes = seen.get(record.target) ?? new Set<string>();
                if (attributes.has(key)) return false;
                attributes.add(key);
                seen.set(record.target, attributes);
                return (
                  record.oldValue !==
                  (record.target as Element).getAttributeNS(
                    record.attributeNamespace,
                    record.attributeName!,
                  )
                );
              })
            )
              rearm();
          });
    mutations?.observe(frame, {
      subtree: true,
      childList: true,
      characterData: true,
      attributes: true,
      attributeOldValue: true,
    });
    const resizes = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(rearm);
    resizes?.observe(frame);
    return () => {
      mutations?.disconnect();
      resizes?.disconnect();
      window.clearTimeout(armTimerRef.current);
    };
  }, [rearm]);
  // Escape and Close return focus to the space's frame.
  // A click outside keeps focus where the viewer put it.
  const closeToSpace = () => {
    // Close first: the host then ignores this focus as a gesture (see `closePendingInput`).
    onCloseRef.current(true);
    areaRef.current?.querySelector("iframe")?.focus({ preventScroll: true });
  };
  const placement = isMobile ? "sheet" : `${position.left},${position.top}`;
  useLayoutEffect(rearm, [placement, rearm]);

  // Activation: a pointer press counts only when both its pointerdown and pointerup land on the
  // same control while the popover is quiet. Keyboard presses (a click with no pointer detail)
  // count, since focus reaches the cards only by the viewer's own action.
  const pressRef = useRef<{ control: Element; at: number; quiet: boolean } | null>(null);
  const onPointerDown = (event: ReactPointerEvent) => {
    const control = controlOf(event.target);
    pressRef.current = control ? { control, at: Date.now(), quiet: quiet() } : null;
    // A press it holds counts as a change too, so clicking on and on never arms the controls.
    if (control && !pressRef.current?.quiet) {
      event.preventDefault();
      rearm();
    }
  };
  const onPointerUp = (event: ReactPointerEvent) => {
    const press = pressRef.current;
    if (!press) return;
    press.quiet =
      press.quiet &&
      controlOf(event.target) === press.control &&
      quiet() &&
      changedAtRef.current <= press.at;
    if (!press.quiet) event.preventDefault();
  };
  const onClick = (event: MouseEvent) => {
    if (event.detail === 0) return;
    if (pressRef.current?.quiet && pressesControl(pressRef.current.control, event.target)) return;
    event.preventDefault();
    event.stopPropagation();
  };
  return (
    <div
      ref={frameRef}
      role="dialog"
      tabIndex={-1}
      onFocus={() => {
        holdsFocusRef.current = true;
      }}
      onBlur={(event) => {
        // Focus moving to an element outside the popover (not a blur to nothing) releases it.
        const next = event.relatedTarget;
        if (next instanceof Node && !frameRef.current?.contains(next))
          holdsFocusRef.current = false;
      }}
      // The shell's Cmd/Ctrl+Enter would answer the open chat's prompt while this is open.
      {...{ [OWNS_COMMAND_ENTER_ATTRIBUTE]: "" }}
      aria-label={`${spaceName} needs you`}
      data-testid="space-pending-input-popover"
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented) return;
        event.preventDefault();
        closeToSpace();
      }}
      style={
        isMobile
          ? keyboardInset > 0
            ? {
                bottom: keyboardInset,
                // The keyboard covers the bottom, so the sheet's header must stay above it.
                maxHeight: `calc(100vh - ${keyboardInset}px - env(safe-area-inset-top, 0px))`,
              }
            : undefined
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
          ? "fixed inset-x-0 bottom-0 max-h-[80vh] rounded-b-none border-x-0 border-b-0 pb-[var(--omnigent-safe-bottom)]"
          : "absolute",
      )}
    >
      <div className="flex items-center gap-2 px-3 pt-2 text-sm text-muted-foreground">
        <span className="min-w-0 flex-1">
          <span className="block truncate font-medium text-foreground">{spaceName} needs you</span>
          <span className="block truncate text-xs">{title}</span>
        </span>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Close"
          title="Close"
          className="mobile-touch-target"
          componentId="spaces.pending_input_popover.close"
          onClick={closeToSpace}
        >
          <XIcon className="size-3.5" />
        </Button>
      </div>
      <div
        ref={cardsRef}
        data-testid="space-pending-input-cards"
        data-armed={armed ? "" : undefined}
        onPointerDownCapture={onPointerDown}
        onPointerUpCapture={onPointerUp}
        onClickCapture={onClick}
        className="group flex flex-col gap-3 p-3 not-data-[armed]:opacity-50"
      >
        {items.length > 0 && (
          <p className="text-sm text-muted-foreground group-data-[armed]:invisible">
            Ready in a moment
          </p>
        )}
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
              sendFailure={failureFor(item)}
              onSubmit={makeSubmit(item)}
            />
          ))
        )}
      </div>
    </div>
  );
}
