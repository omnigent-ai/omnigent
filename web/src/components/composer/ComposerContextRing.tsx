import { useCallback, useEffect, useRef, useState, type Ref } from "react";

import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useFlyoutBoundary } from "@/hooks/useFlyoutBoundary";
import { formatTokenCount } from "@/lib/formatCost";
import { cn } from "@/lib/utils";

/** Circumference of the progress ring (r=5.5). */
const RING_CIRCUMFERENCE = 2 * Math.PI * 5.5;

/** Id of the context tray, which the ring controls. */
export const CONTEXT_TRAY_ID = "composer-context-tray";

/**
 * Whole-number percentage of the context window used, clamped to 100, or
 * ``null`` when either figure is unknown or the window is not positive.
 */
export function contextUsedPercent(
  contextWindow: number | null,
  tokensUsed: number | null,
): number | null {
  if (contextWindow == null || contextWindow <= 0 || tokensUsed == null) return null;
  return Math.round(Math.min(tokensUsed / contextWindow, 1) * 100);
}

/** Shared look of the ring's hover summary, as a tooltip or as a hover card. */
const SUMMARY_CLASS = "flex-col items-start gap-0 px-3 py-2 text-left text-sm";

/**
 * Compact context-usage ring for the composer workspace bar.
 *
 * Grayscale by design — a near-full context window is a neutral fact, not an
 * error, so the ring never escalates to warning/destructive colors. Self-nulls
 * when there is nothing to show, so the landing/pre-session window (no context
 * figures) renders nothing.
 *
 * @param contextWindow - Total context window in tokens; ``<= 0``/``null``
 *   renders nothing (``0/0`` would be ``NaN%``).
 * @param tokensUsed - Tokens consumed so far, or ``null`` when unknown.
 * @param onToggleBreakdown - Opens or closes the session's context tray. With
 *   it, a click on the ring or on the hover card's headline toggles the tray;
 *   without it (no session yet) the ring is a plain tooltip.
 * @param breakdownOpen - Whether the tray is open; the hover summary stays
 *   quiet while it is.
 * @param triggerRef - Receives the ring, so a closing tray can hand focus back.
 */
export function ComposerContextRing({
  contextWindow,
  tokensUsed,
  onToggleBreakdown,
  breakdownOpen = false,
  triggerRef,
  className,
}: {
  contextWindow: number | null;
  tokensUsed: number | null;
  onToggleBreakdown?: () => void;
  breakdownOpen?: boolean;
  triggerRef?: Ref<HTMLButtonElement>;
  className?: string;
}) {
  const [summaryOpen, setSummaryOpen] = useState(false);
  const ringElement = useRef<HTMLButtonElement | null>(null);
  // Focus handed back by a closing tray should not pop the summary straight up again.
  const quietFocus = useRef(false);
  const wasBreakdownOpen = useRef(breakdownOpen);
  useEffect(() => {
    if (wasBreakdownOpen.current && !breakdownOpen) {
      // Only a close that handed focus back to the ring arms it; an outside click does not.
      quietFocus.current = ringElement.current?.matches(":focus") ?? false;
      setSummaryOpen(false);
    }
    wasBreakdownOpen.current = breakdownOpen;
  }, [breakdownOpen]);
  const onSummaryOpenChange = useCallback((next: boolean) => {
    if (!next || !quietFocus.current) setSummaryOpen(next);
  }, []);
  const [setBoundaryTrigger, summaryBoundary] = useFlyoutBoundary<HTMLButtonElement>();
  const setTrigger = useCallback(
    (element: HTMLButtonElement | null) => {
      ringElement.current = element;
      setBoundaryTrigger(element);
      if (typeof triggerRef === "function") triggerRef(element);
      else if (triggerRef) (triggerRef as { current: HTMLButtonElement | null }).current = element;
    },
    [setBoundaryTrigger, triggerRef],
  );

  const usedPct = contextUsedPercent(contextWindow, tokensUsed);
  if (contextWindow == null || tokensUsed == null || usedPct === null) return null;

  // Arc, %, label, and summary all encode context USED: a fresh session
  // shows an empty ring at 0% and the ring fills as context is consumed.
  const usedArc = Math.min(tokensUsed / contextWindow, 1) * RING_CIRCUMFERENCE;
  const interactive = onToggleBreakdown != null;

  const ring = (
    <button
      ref={setTrigger}
      type="button"
      data-testid="composer-context-ring"
      className={cn(
        "flex shrink-0 items-center rounded-full bg-transparent p-0 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-offset-2 focus-visible:ring-offset-background",
        className,
      )}
      aria-label={`${usedPct}% of context used`}
      aria-expanded={interactive ? breakdownOpen : undefined}
      aria-controls={interactive && breakdownOpen ? CONTEXT_TRAY_ID : undefined}
      onClick={
        interactive
          ? () => {
              setSummaryOpen(false);
              onToggleBreakdown();
            }
          : undefined
      }
      onPointerEnter={() => {
        quietFocus.current = false;
      }}
      onBlur={() => {
        quietFocus.current = false;
      }}
    >
      {/* Tight stroke bounds keep the visible icon-to-label gap consistent. */}
      <svg viewBox="1.5 1.5 13 13" width="13" height="13" fill="none" aria-hidden="true">
        {/* Track */}
        <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeWidth="2" opacity="0.2" />
        {/* Used arc — skipped at 0, where round linecaps would still paint a dot. */}
        {usedArc > 0 && (
          <circle
            cx="8"
            cy="8"
            r="5.5"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeDasharray={`${usedArc} ${RING_CIRCUMFERENCE}`}
            transform="rotate(-90 8 8)"
          />
        )}
      </svg>
    </button>
  );
  const tokensLine = (
    <p className="tabular-nums text-neutral-400 leading-tight dark:text-muted-foreground">
      {formatTokenCount(tokensUsed)} / {formatTokenCount(contextWindow)} tokens
    </p>
  );

  if (!interactive) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>{ring}</TooltipTrigger>
        <TooltipContent side="top" collisionBoundary={summaryBoundary} className={SUMMARY_CLASS}>
          <p className="tabular-nums text-ui leading-tight">{usedPct}% context used</p>
          {tokensLine}
        </TooltipContent>
      </Tooltip>
    );
  }

  // A hover card rather than a tooltip, so the pointer can reach the headline link.
  return (
    <HoverCard
      open={summaryOpen && !breakdownOpen}
      onOpenChange={onSummaryOpenChange}
      openDelay={300}
      closeDelay={150}
    >
      <HoverCardTrigger asChild>{ring}</HoverCardTrigger>
      <HoverCardContent
        side="top"
        sideOffset={8}
        collisionBoundary={summaryBoundary}
        className={cn(
          "menu-surface inline-flex w-fit max-w-xs rounded-lg bg-popover shadow-tooltip ring-0",
          SUMMARY_CLASS,
        )}
      >
        {/* Mirrors the ring's own click, which is the keyboard path to the tray. */}
        <button
          type="button"
          tabIndex={-1}
          className="cursor-pointer rounded-sm tabular-nums text-ui leading-tight underline decoration-current/40 underline-offset-2 hover:decoration-current"
          onClick={() => {
            setSummaryOpen(false);
            onToggleBreakdown();
            // The card unmounts; keep focus on the ring so Escape still reaches the tray.
            ringElement.current?.focus();
          }}
        >
          {usedPct}% context used
        </button>
        {tokensLine}
      </HoverCardContent>
    </HoverCard>
  );
}
