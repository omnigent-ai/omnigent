import { Fragment, useState } from "react";
import { ChevronRightIcon } from "lucide-react";

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { formatTokenCount } from "@/lib/formatCost";
import type {
  ContextBreakdownAttachment,
  ContextBreakdownCategory,
  ContextCategoryKind,
  ContextCategorySource,
  SessionContextBreakdown,
} from "@/lib/sessionsApi";
import { formatBytes } from "@/shell/fileStatusUtils";
import { cn } from "@/lib/utils";

/** Segment and swatch colour per row kind, from the theme's chart palette. */
const KIND_COLOR_CLASS: Partial<Record<ContextCategoryKind, string>> = {
  system_prompt: "bg-chart-5",
  skills: "bg-chart-2",
  tools: "bg-status-purple",
  attachments: "bg-chart-4",
  history: "bg-chart-1",
  message: "bg-[color-mix(in_oklab,var(--status-red)_60%,var(--chart-4))]",
  other: "bg-chart-3",
};

function kindColorClass(kind: ContextCategoryKind): string {
  return KIND_COLOR_CLASS[kind] ?? "bg-muted-foreground";
}

/** Whether a row takes a segment of the bar: it has a figure and is not the free track. */
function hasSegment(category: ContextBreakdownCategory): category is ContextBreakdownCategory & {
  tokens: number;
} {
  return category.kind !== "free" && category.tokens != null && category.tokens > 0;
}

interface BreakdownRowProps {
  label: string;
  tokens: number | null;
  source: ContextCategorySource;
  detail?: string | null;
  /** Replaces the token figure, e.g. "In workspace". */
  valueLabel?: string;
  /** Swatch colour class; ``null`` draws a neutral outline. Nested rows have none. */
  swatchClass?: string | null;
  nested?: boolean;
  testId?: string;
}

function BreakdownRow({
  label,
  tokens,
  source,
  detail,
  valueLabel,
  swatchClass,
  nested = false,
  testId,
}: BreakdownRowProps) {
  // A row with no figure says why in place of a number, so its detail need not repeat it.
  const stateText = tokens == null ? (detail?.startsWith("Not ") ? detail : "Not measured") : null;
  const value =
    valueLabel ??
    stateText ??
    `${source === "estimated" ? "~" : ""}${formatTokenCount(tokens ?? 0)}`;
  const muted = nested || valueLabel != null || stateText != null;
  const secondary = detail && detail !== stateText ? detail : null;
  return (
    <li
      data-testid={testId}
      data-source={source}
      className={cn("flex min-w-0 flex-col", nested && "pl-3")}
      title={secondary ?? undefined}
    >
      <div className="flex min-w-0 items-center gap-2">
        {swatchClass !== undefined && (
          <span
            aria-hidden="true"
            data-testid="context-swatch"
            className={cn(
              "size-2.5 shrink-0 rounded-[3px]",
              swatchClass ?? "ring-1 ring-inset ring-muted-foreground/50",
            )}
          />
        )}
        <span
          className={cn(
            "min-w-0 flex-1 truncate",
            nested ? "text-xs text-muted-foreground" : "text-sm text-foreground",
          )}
        >
          {label}
        </span>
        <span
          className={cn(
            "shrink-0 tabular-nums",
            nested ? "text-xs" : "text-sm",
            muted ? "text-muted-foreground" : "text-foreground",
          )}
        >
          {value}
        </span>
      </div>
      {secondary ? (
        <span
          className={cn(
            "truncate text-[11px] leading-4 text-muted-foreground",
            swatchClass !== undefined && "pl-[18px]",
          )}
        >
          {secondary}
        </span>
      ) : null}
    </li>
  );
}

/**
 * One thin bar split per row with a figure, each segment its share of the
 * window; the unused space stays as the empty track.
 */
function UsageBar({
  categories,
  windowTokens,
}: {
  categories: readonly ContextBreakdownCategory[];
  windowTokens: number;
}) {
  // Estimates can run past the window; the bar never does.
  let remaining = 100;
  const segments = categories.filter(hasSegment).flatMap((category) => {
    const share = Math.min((category.tokens / windowTokens) * 100, remaining);
    remaining -= share;
    return share > 0 ? [{ category, share }] : [];
  });
  return (
    <div
      aria-hidden="true"
      data-testid="context-usage-bar"
      className="flex h-1.5 w-full overflow-hidden rounded-full bg-muted"
    >
      {/* The used span takes its share of the track; segments split it, gaps included. */}
      <div className="flex h-full gap-px" style={{ width: `${100 - remaining}%` }}>
        {segments.map(({ category, share }) => (
          <span
            key={`${category.origin}-${category.kind}`}
            data-testid={`context-segment-${category.kind.replaceAll("_", "-")}`}
            className={cn("h-full min-w-[2px]", kindColorClass(category.kind))}
            style={{ flex: `${share} 1 0%` }}
          />
        ))}
      </div>
    </div>
  );
}

function attachmentRow(attachment: ContextBreakdownAttachment, index: number) {
  const name = attachment.filename ?? "Attachment";
  const size = attachment.bytes != null ? formatBytes(attachment.bytes) : null;
  const label = size ? `${name} · ${size}` : name;
  const key = `${attachment.fileId ?? name}-${index}`;
  if (attachment.delivery === "workspace") {
    return (
      <BreakdownRow
        key={key}
        nested
        label={label}
        tokens={null}
        source="unknown"
        valueLabel="In workspace"
      />
    );
  }
  if (attachment.delivery === "missing") {
    return (
      <BreakdownRow
        key={key}
        nested
        label={label}
        tokens={null}
        source="unknown"
        valueLabel="Not delivered"
      />
    );
  }
  return (
    <BreakdownRow
      key={key}
      nested
      label={label}
      tokens={attachment.estimatedTokens}
      source={attachment.estimatedTokens == null ? "unknown" : "estimated"}
      valueLabel={attachment.estimatedTokens == null ? "Size only" : undefined}
    />
  );
}

/** The per-file attachment rows, folded by default to keep the breakdown short. */
function AttachmentList({ attachments }: { attachments: ContextBreakdownAttachment[] }) {
  const [open, setOpen] = useState(false);
  const count = attachments.length;
  return (
    <li className="pl-[18px]">
      <Collapsible open={open} onOpenChange={setOpen}>
        <CollapsibleTrigger className="-mx-1.5 flex cursor-pointer items-center gap-1 rounded-md px-1.5 py-0.5 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50">
          <ChevronRightIcon
            aria-hidden
            className={cn("size-3 transition-transform", open && "rotate-90")}
          />
          {open
            ? "Hide attachments"
            : `Show ${count} ${count === 1 ? "attachment" : "attachments"}`}
        </CollapsibleTrigger>
        <CollapsibleContent>
          <ul className="mt-1.5 flex flex-col gap-1.5" aria-label="Attachments">
            {attachments.map(attachmentRow)}
          </ul>
        </CollapsibleContent>
      </Collapsible>
    </li>
  );
}

/** The row title for a category the server resolved. */
function categoryLabel(category: ContextBreakdownCategory): string {
  switch (category.kind) {
    case "system_prompt":
      return "System prompt";
    case "skills":
      return category.count == null ? "Skill listing" : `Skill listing (${category.count})`;
    case "tools":
      return "Tool definitions";
    case "attachments":
      return category.count == null ? "Attachments" : `Attachments (${category.count})`;
    case "history":
      return "Conversation history";
    case "message":
      return "Current message";
    case "other":
      return "Other";
    case "free":
      return "Free space";
    default:
      // A kind added by a newer server still gets a readable row.
      return String(category.kind).replaceAll("_", " ");
  }
}

/** What a turn rejected as too long for the window started with, as the server resolved it. */
function FailedAttempt({
  attempt,
}: {
  attempt: NonNullable<SessionContextBreakdown["failedAttempt"]>;
}) {
  return (
    <div
      className="flex flex-col gap-1.5 border-t border-border pt-2"
      data-testid="context-failed-attempt"
    >
      <div className="flex flex-col gap-0.5">
        <span className="text-sm font-medium text-foreground">Last request was too long</span>
        <span className="text-xs tabular-nums text-muted-foreground">
          About {formatTokenCount(attempt.totalTokens)} tokens when the turn started, by source
        </span>
      </div>
      <ul className="flex flex-col gap-1.5" aria-label="What the rejected request carried">
        {attempt.categories.map((category) => (
          <BreakdownRow
            key={`${category.origin}-${category.kind}`}
            label={categoryLabel(category)}
            tokens={category.tokens}
            source={category.source}
            detail={category.detail}
          />
        ))}
      </ul>
    </div>
  );
}

/** Renders server-resolved rows, using the ring's measured usage until the response arrives. */
export function ComposerContextBreakdown({
  contextWindow,
  tokensUsed,
  breakdown,
  status,
}: {
  contextWindow: number;
  tokensUsed: number;
  breakdown: SessionContextBreakdown | undefined;
  status: "pending" | "error" | "success";
}) {
  const measured = status === "success" ? breakdown?.measured : null;
  // Both the ring's figure and the server's are the provider's report, never an estimate.
  const total = measured?.totalTokens ?? tokensUsed;
  const windowTokens = measured?.contextWindow || contextWindow;
  const usedPct = Math.round(Math.min(total / windowTokens, 1) * 100);
  const categories = status === "success" ? (breakdown?.categories ?? []) : [];
  return (
    <div className="flex flex-col gap-2.5" data-testid="composer-context-breakdown">
      <div className="flex items-baseline justify-between gap-2 text-sm tabular-nums">
        <span className="text-foreground">{usedPct}% full</span>
        <span className="text-muted-foreground">
          {formatTokenCount(total)} / {formatTokenCount(windowTokens)} tokens
        </span>
      </div>
      <UsageBar categories={categories} windowTokens={windowTokens} />
      {status === "pending" ? (
        <p className="text-xs text-muted-foreground">Estimating what fills the window…</p>
      ) : status === "error" || breakdown == null ? (
        <p className="text-xs text-muted-foreground">
          A breakdown isn't available for this session.
        </p>
      ) : (
        <ul className="flex flex-col gap-1.5" aria-label="What fills the context window">
          {breakdown.categories.map((category) => (
            <Fragment key={`${category.origin}-${category.kind}`}>
              <BreakdownRow
                testId={`context-row-${category.kind.replaceAll("_", "-")}`}
                label={categoryLabel(category)}
                tokens={category.tokens}
                source={category.source}
                detail={category.detail}
                swatchClass={
                  category.kind === "free"
                    ? "bg-muted ring-1 ring-inset ring-border"
                    : category.tokens != null
                      ? kindColorClass(category.kind)
                      : null
                }
              />
              {category.kind === "attachments" && breakdown.attachments.length > 0 ? (
                <AttachmentList attachments={breakdown.attachments} />
              ) : null}
            </Fragment>
          ))}
        </ul>
      )}
      {status === "success" && breakdown?.failedAttempt ? (
        <FailedAttempt attempt={breakdown.failedAttempt} />
      ) : null}
      <p className="text-[11px] leading-4 text-muted-foreground">
        Total measured on the last turn. ~ marks estimates, about {breakdown?.bytesPerToken ?? 4}{" "}
        bytes per token.
      </p>
    </div>
  );
}
