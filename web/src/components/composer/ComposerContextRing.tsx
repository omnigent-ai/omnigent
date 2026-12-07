import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useFlyoutBoundary } from "@/hooks/useFlyoutBoundary";
import { formatTokenCount } from "@/lib/formatCost";
import { cn } from "@/lib/utils";

/** Circumference of the progress ring (r=5.5). */
const RING_CIRCUMFERENCE = 2 * Math.PI * 5.5;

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
 */
export function ComposerContextRing({
  contextWindow,
  tokensUsed,
  className,
}: {
  contextWindow: number | null;
  tokensUsed: number | null;
  className?: string;
}) {
  const [setTrigger, tooltipBoundary] = useFlyoutBoundary<HTMLButtonElement>();
  const usedPct = contextUsedPercent(contextWindow, tokensUsed);
  if (contextWindow == null || tokensUsed == null || usedPct === null) return null;

  // Arc, %, label, and tooltip all encode context USED: a fresh session
  // shows an empty ring at 0% and the ring fills as context is consumed.
  const usedArc = Math.min(tokensUsed / contextWindow, 1) * RING_CIRCUMFERENCE;

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          ref={setTrigger}
          type="button"
          data-testid="composer-context-ring"
          className={cn(
            "flex shrink-0 items-center rounded-full bg-transparent p-0 text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-offset-2 focus-visible:ring-offset-background",
            className,
          )}
          aria-label={`${usedPct}% of context used`}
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
      </TooltipTrigger>
      <TooltipContent
        side="top"
        collisionBoundary={tooltipBoundary}
        className="flex-col items-start gap-0 px-3 py-2 text-left text-sm"
      >
        <p className="tabular-nums text-ui leading-tight">{usedPct}% context used</p>
        <p className="tabular-nums text-neutral-400 leading-tight dark:text-muted-foreground">
          {formatTokenCount(tokensUsed)} / {formatTokenCount(contextWindow)} tokens
        </p>
      </TooltipContent>
    </Tooltip>
  );
}
