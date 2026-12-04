import type { ReactNode, SyntheticEvent } from "react";
import {
  BadgeCheckIcon,
  CalendarClockIcon,
  CircleAlertIcon,
  CircleCheckIcon,
  HandIcon,
  LayersIcon,
  type LucideIcon,
  MessageCircleQuestionMarkIcon,
  RadioIcon,
  RefreshCwIcon,
  ShieldAlertIcon,
  ShieldCheckIcon,
  TagIcon,
  Undo2Icon,
  UserRoundCheckIcon,
  UserRoundIcon,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { NeedsResponseBadge } from "@/components/NeedsResponseBadge";
import { getCurrentUserId } from "@/lib/identity";
import { isServerRestartError } from "@/lib/serverRestart";
import type { TicketLabel, TicketShipStatus, TicketWaitingOn } from "@/lib/projectTicketsApi";
import { cn } from "@/lib/utils";

import { untilLabel } from "./ticketStall";
import { needsWhom, type NeedsWhom } from "./ticketWaitingOn";

export { TicketStageIcon } from "./TicketStageAppearance";

export function TicketLabels({
  labels: allLabels,
  compact = false,
  waitingOn,
  commitBase = null,
  className,
}: {
  labels: TicketLabel[];
  compact?: boolean;
  /**
   * Where the ticket's sign-off commits can be opened, from {@link githubCommitBase}: set only
   * once they're upstream (the ticket is merged) and the project names its GitHub repository.
   */
  commitBase?: string | null;
  /** Who the ask waits on; null hides an answered ask's tag, undefined keeps the generic one. */
  waitingOn?: TicketWaitingOn | null;
  /** Extra layout classes, e.g. `contents` to flow the chips into the parent's row. */
  className?: string;
}) {
  const whom = needsWhom(waitingOn, getCurrentUserId());
  const labels = allLabels.filter(
    (label) =>
      !(whom === null && label.key === "needs-human") &&
      // A card leaves out the ticket's classification and assignee; the panel still lists them.
      !(compact && (label.key === KIND_LABEL_KEY || label.key === ASSIGNEE_LABEL_KEY)),
  );
  const approvedSha = labels.find((label) => label.key === APPROVED_LABEL_KEY)?.value ?? null;
  if (compact) return <CardLabelIcons labels={labels} whom={whom} approvedSha={approvedSha} />;
  if (labels.length === 0) return null;
  return (
    <div className={cn("flex min-w-0 flex-wrap gap-1.5", className)}>
      {keepGatesTogether(labels).map((label) =>
        label.key === "needs-human" ? (
          <NeedsWhomBadge key={label.key} whom={whom} question={label.value || undefined} />
        ) : label.key === ASSIGNEE_LABEL_KEY && label.value ? (
          <AssigneeBadge key={label.key} name={label.value} />
        ) : isGateLabel(label) ? (
          <GateShaBadge
            key={label.key}
            label={label}
            approvedSha={approvedSha}
            commitBase={commitBase}
          />
        ) : (
          <TicketLabelBadge key={label.key} label={label} />
        ),
      )}
    </div>
  );
}

/** A card shows at most this many label chips; past it, the last one is a "+N". */
const CARD_LABEL_CHIPS = 4;

interface CardLabel {
  key: string;
  Icon: LucideIcon;
  tone: "muted" | "success" | "warning" | "you";
  /** The tooltip, and the icon's accessible name. */
  description: string;
  testId?: string;
}

const CARD_LABEL_TONES: Record<CardLabel["tone"], string> = {
  muted: "bg-muted/60 text-muted-foreground",
  success: "border border-success/40 bg-success/10 text-success",
  warning: "border border-warning/50 bg-warning/10 text-warning",
  you: "needs-you-tag",
};

const CARD_SIGN_OFFS: Record<string, string> = {
  "product-ok": "Product approval",
  "owner-ok": "Owner approval",
  "push-ok": "Push approval",
};

function withDetail(name: string, detail: string | null | undefined): string {
  const text = detail?.trim();
  return text ? `${name}: ${text}` : name;
}

/** What one label looks like as a card icon, and what its tooltip says. */
function cardLabel(label: TicketLabel, whom: NeedsWhom, approvedSha: string | null): CardLabel {
  const { key, value } = label;
  if (key === "needs-human") {
    if (whom?.kind === "you")
      return {
        key,
        Icon: HandIcon,
        tone: "you",
        description: withDetail("Needs your input", value),
        testId: "needs-you",
      };
    return {
      key,
      Icon: MessageCircleQuestionMarkIcon,
      tone: "muted",
      description: withDetail(whom?.kind === "other" ? whom.title : "Needs response", value),
      testId: whom?.kind === "other" ? "needs-other" : "needs-response",
    };
  }
  if (isGateLabel(label)) {
    const short = label.value.slice(0, 7);
    const testId = `ticket-gate-${key}`;
    if (key === APPROVED_LABEL_KEY)
      return {
        key,
        Icon: CircleCheckIcon,
        tone: "muted",
        description: `Reviewed and approved at commit ${short}`,
        testId,
      };
    // Verification is for one commit; a newer approval means it no longer covers the head.
    return approvedSha !== null && approvedSha !== label.value
      ? {
          key,
          Icon: BadgeCheckIcon,
          tone: "warning",
          description: `Verified at commit ${short}, not the approved ${approvedSha.slice(0, 7)}`,
          testId,
        }
      : {
          key,
          Icon: BadgeCheckIcon,
          tone: "success",
          description: `Verified at commit ${short}`,
          testId,
        };
  }
  if (key === "risk")
    return { key, Icon: ShieldAlertIcon, tone: "muted", description: withDetail("Risk", value) };
  if (key === "risk-ok")
    return {
      key,
      Icon: ShieldCheckIcon,
      tone: "muted",
      description: withDetail("Risk approval", value),
    };
  if (key in CARD_SIGN_OFFS)
    return {
      key,
      Icon: UserRoundCheckIcon,
      tone: "muted",
      description: withDetail(CARD_SIGN_OFFS[key], value),
    };
  if (key === "epic")
    return { key, Icon: LayersIcon, tone: "muted", description: withDetail("Epic", value) };
  if (key === "waiting") {
    const wait = untilLabel(value ?? "");
    return {
      key,
      Icon: CalendarClockIcon,
      tone: "muted",
      description: `${wait.label}: ${wait.detail}`,
    };
  }
  if (key === "reverted-by")
    return {
      key,
      Icon: Undo2Icon,
      tone: "muted",
      description: value?.trim()
        ? `Reverted by ${FULL_SHA.test(value) ? value.slice(0, 7) : value.trim()}`
        : "Reverted",
    };
  return { key, Icon: TagIcon, tone: "muted", description: withDetail(key, value) };
}

/** The card's labels as icons, most urgent first, each naming itself in a tooltip at once. */
function CardLabelIcons({
  labels,
  whom,
  approvedSha,
}: {
  labels: TicketLabel[];
  whom: NeedsWhom;
  approvedSha: string | null;
}) {
  const hasVerified = labels.some(
    (label) => label.key === VERIFIED_LABEL_KEY && isGateLabel(label),
  );
  const rank = (label: TicketLabel) =>
    label.key === "needs-human" ? 0 : isGateLabel(label) ? 1 : 2;
  const items = labels
    // One sign-off icon: verified (green, or amber when stale) stands for both.
    .filter((label) => !(hasVerified && label.key === APPROVED_LABEL_KEY))
    .map((label, index) => ({ label, index }))
    .sort((a, b) => rank(a.label) - rank(b.label) || a.index - b.index)
    .map(({ label }) => cardLabel(label, whom, approvedSha));
  // Nothing left to show (only a kind or assignee): no empty row to leave a gap.
  if (items.length === 0) return null;
  const shown = items.length > CARD_LABEL_CHIPS ? CARD_LABEL_CHIPS - 1 : items.length;
  const hidden = items.slice(shown);
  const more = `${hidden.length} more ${hidden.length === 1 ? "label" : "labels"}`;
  return (
    <div role="group" aria-label="Ticket labels" className="flex min-w-0 items-center gap-1.5">
      {items.slice(0, shown).map(({ key, Icon, tone, description, testId }) => (
        <InstantTooltip key={key} content={description}>
          <span
            role="img"
            tabIndex={0}
            aria-label={description}
            data-testid={testId}
            className={cn(CARD_LABEL_CHIP_CLASS, "size-5.5 justify-center", CARD_LABEL_TONES[tone])}
          >
            <Icon aria-hidden className="size-3.5" />
          </span>
        </InstantTooltip>
      ))}
      {hidden.length > 0 && (
        <InstantTooltip
          content={
            <>
              <span className="font-medium">{more}</span>
              <ul className="text-muted-foreground">
                {hidden.map(({ key, description }) => (
                  <li key={key}>{description}</li>
                ))}
              </ul>
            </>
          }
          className="flex-col items-start gap-0.5"
        >
          <span
            role="img"
            tabIndex={0}
            aria-label={`${more}: ${hidden.map(({ description }) => description).join("; ")}`}
            data-testid="ticket-more-labels"
            className={cn(
              CARD_LABEL_CHIP_CLASS,
              "px-1.5 text-xs tabular-nums",
              CARD_LABEL_TONES.muted,
            )}
          >
            +{hidden.length}
          </span>
        </InstantTooltip>
      )}
    </div>
  );
}

const CARD_LABEL_CHIP_CLASS =
  "inline-flex h-5.5 shrink-0 items-center rounded-md outline-none focus-visible:ring-2 focus-visible:ring-ring";

/** The tooltip is portaled, but React still hands its events to the card's link and drag handle. */
function stopAtTooltip(event: SyntheticEvent) {
  event.stopPropagation();
}

/** A board tooltip that opens at once on hover or keyboard focus, as card icons need. */
export function InstantTooltip({
  content,
  className,
  children,
}: {
  content: ReactNode;
  className?: string;
  children: ReactNode;
}) {
  // Its own provider: no delay, and usable outside the app's slower default.
  return (
    <TooltipProvider delayDuration={0} skipDelayDuration={0}>
      <Tooltip>
        <TooltipTrigger asChild>{children}</TooltipTrigger>
        <TooltipContent
          side="top"
          collisionPadding={8}
          className={cn(
            "max-w-[min(18rem,var(--radix-tooltip-content-available-width))] wrap-anywhere",
            className,
          )}
          onClick={stopAtTooltip}
          onPointerDown={stopAtTooltip}
        >
          {content}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export const APPROVED_LABEL_KEY = "approved";
export const KIND_LABEL_KEY = "kind";
export const VERIFIED_LABEL_KEY = "verified";
const FULL_SHA = /^[0-9a-f]{40}$/;
/**
 * The commit URL prefix for a project's GitHub repository, e.g.
 * `https://github.com/acme/widgets/commit/`, from its `https://` or `git@` URL; null for any
 * other host or an unreadable URL, so a commit link never guesses where the code lives.
 */
export function githubCommitBase(repositoryUrl: string | null | undefined): string | null {
  const match =
    /^(?:https:\/\/github\.com\/|git@github\.com:)([\w.-]+)\/([\w.-]+?)(?:\.git)?\/?$/.exec(
      repositoryUrl?.trim() ?? "",
    );
  return match ? `https://github.com/${match[1]}/${match[2]}/commit/` : null;
}

/** `approved` and `verified` name the exact commit they sign off. */
function isGateLabel(label: TicketLabel): label is TicketLabel & { value: string } {
  return (
    (label.key === APPROVED_LABEL_KEY || label.key === VERIFIED_LABEL_KEY) &&
    FULL_SHA.test(label.value ?? "")
  );
}

/** `verified` reads right after `approved`, wherever approved sits. */
function keepGatesTogether(labels: TicketLabel[]): TicketLabel[] {
  const verified = labels.find((label) => label.key === VERIFIED_LABEL_KEY);
  if (!verified || !labels.some((label) => label.key === APPROVED_LABEL_KEY)) return labels;
  return labels.flatMap((label) =>
    label === verified ? [] : label.key === APPROVED_LABEL_KEY ? [label, verified] : [label],
  );
}

/** A sign-off on one commit: its key and short SHA, the full SHA on hover. */
function GateShaBadge({
  label,
  approvedSha,
  commitBase,
}: {
  label: TicketLabel & { value: string };
  approvedSha: string | null;
  /** The commit URL prefix once the commit is upstream, else null for a plain SHA. */
  commitBase: string | null;
}) {
  const verified = label.key === VERIFIED_LABEL_KEY;
  // Verification is for one commit; a newer approval means it no longer covers the head.
  const stale = verified && approvedSha !== null && approvedSha !== label.value;
  const Icon = verified ? BadgeCheckIcon : CircleCheckIcon;
  const description = stale
    ? `verified ${label.value}, not the approved ${approvedSha}`
    : `${label.key} ${label.value}`;
  return (
    <Badge
      variant="outline"
      title={description}
      aria-label={description}
      data-testid={`ticket-gate-${label.key}`}
      className={cn(
        "h-5 shrink-0 gap-1 rounded-md px-1.5 py-0 text-xs font-medium",
        !verified && "border-border bg-muted/60 text-muted-foreground",
        verified && !stale && "border-success/40 bg-success/10 text-success",
        stale && "border-warning/50 bg-warning/10 text-warning",
      )}
    >
      <Icon aria-hidden className="size-3 shrink-0" />
      {label.key}
      {/* Before it's merged the commit isn't upstream yet, so a link there would 404. */}
      {commitBase && !stale ? (
        <a
          href={`${commitBase}${label.value}`}
          target="_blank"
          rel="noreferrer"
          title="Open this commit on GitHub"
          aria-label={`Open commit ${label.value.slice(0, 7)} on GitHub`}
          className="rounded-sm font-mono text-[0.6875rem] tracking-tight underline decoration-current/40 underline-offset-2 hover:decoration-current focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          {label.value.slice(0, 7)}
        </a>
      ) : (
        <span className="font-mono text-[0.6875rem] tracking-tight">{label.value.slice(0, 7)}</span>
      )}
      {stale && <span className="font-normal">≠ approved</span>}
    </Badge>
  );
}

/** Whether the ticket's landed commit is running in this app, or waits for a restart. */
export function TicketShipStatusBadge({ status }: { status: TicketShipStatus }) {
  const live = status.state === "live";
  const Icon = live ? RadioIcon : RefreshCwIcon;
  // About the server's code: a web-only change follows its rebuild, not the restart.
  const description = live
    ? `${status.sha} is in the server code this app runs (${status.running_commit})`
    : `${status.sha} has landed, but the server still runs ${status.running_commit}; it shows up after a restart`;
  return (
    <Badge
      variant="outline"
      title={description}
      data-testid="ticket-ship-status"
      data-state={status.state}
      className={cn(
        "h-5 shrink-0 gap-1 rounded-md px-1.5 py-0 text-xs font-medium",
        live
          ? "border-success/40 bg-success/10 text-success"
          : "border-warning/50 bg-warning/10 text-warning",
      )}
    >
      <Icon aria-hidden className="size-3 shrink-0" />
      {live ? "Live in this app" : "Landed, waiting for a restart"}
    </Badge>
  );
}

/** Ticket label naming the project identity that owns the ticket, e.g. `assignee: PM`. */
export const ASSIGNEE_LABEL_KEY = "assignee";

/** The owning identity, shown as a person chip rather than a plain label. */
function AssigneeBadge({ name }: { name: string }) {
  return (
    <Badge
      variant="outline"
      title={`Assigned to ${name}`}
      aria-label={`Assigned to ${name}`}
      data-testid="ticket-assignee"
      // A long role name wraps inside the chip rather than being cut off.
      className="h-auto min-h-5 max-w-full gap-1 rounded-full border-transparent bg-primary/10 px-1.5 py-0 text-left text-xs font-medium whitespace-normal text-primary wrap-anywhere"
    >
      <UserRoundIcon className="size-3 shrink-0" />
      <span>{name}</span>
    </Badge>
  );
}

function TicketLabelBadge({ label }: { label: TicketLabel }) {
  return (
    <Badge
      variant="secondary"
      title={label.value || undefined}
      className="h-auto min-h-5 max-w-full whitespace-normal text-left wrap-anywhere"
    >
      {`${label.key}${label.value ? `: ${label.value}` : ""}`}
    </Badge>
  );
}

export function TicketError({ error }: { error: Error | null }) {
  return error ? (
    <p role="alert" className="text-sm text-destructive">
      {error.message}
    </p>
  ) : null;
}

/** Hides a restart's failure while earlier data is still on screen; the banner covers it. */
export function shownLoadError(error: Error | null, hasData: boolean): Error | null {
  return error && hasData && isServerRestartError(error) ? null : error;
}

/**
 * A calm notice for a view that failed to load. During a restart a background
 * load shows nothing over earlier data, or a quiet wait when there is none; the
 * banner says why and refetches once the app is back. A failed *action* still
 * shows its message. Other failures get a soft red.
 */
export function TicketLoadError({
  error,
  message,
  onRetry,
  className,
  hasData = false,
  action = false,
}: {
  error: Error | null;
  /** Shown instead of the error's own message. */
  message?: string;
  onRetry?: () => void;
  className?: string;
  /** The view still shows earlier data. */
  hasData?: boolean;
  /** The error came from something the user just did, such as a save. */
  action?: boolean;
}) {
  if (!error) return null;
  const restarting = isServerRestartError(error);
  if (restarting && !action) {
    if (hasData) return null;
    return (
      <div
        role="status"
        data-tone="restart"
        className={cn("flex items-center gap-2 py-2 text-sm text-muted-foreground", className)}
      >
        <Spinner aria-hidden className="size-3.5" />
        Waiting for Omnigent to come back…
      </div>
    );
  }
  const Icon = restarting ? RefreshCwIcon : CircleAlertIcon;
  return (
    <div
      role="alert"
      data-tone={restarting ? "restart" : "error"}
      className={cn(
        "flex items-start gap-2 rounded-lg border px-3 py-2 text-sm",
        restarting
          ? "border-border/60 bg-muted/40 text-muted-foreground"
          : "border-destructive/20 bg-destructive/5 text-destructive/90",
        className,
      )}
    >
      <Icon aria-hidden className="mt-0.5 size-4 shrink-0" />
      <span className="min-w-0 flex-1 wrap-anywhere">{message ?? error.message}</span>
      {onRetry && (
        <Button variant="ghost" size="xs" className="-my-0.5 shrink-0" onClick={onRetry}>
          Try again
        </Button>
      )}
    </div>
  );
}

/** "Needs your input" in the strong accent, someone else's ask in quiet grey. */
function NeedsWhomBadge({ whom, question }: { whom: NeedsWhom; question?: string }) {
  if (whom?.kind === "you")
    return (
      <NeedsResponseBadge
        title={question}
        data-testid="needs-you"
        // The accent darkened per theme for AA contrast with white text; see index.css.
        className="needs-you-tag"
      >
        Needs your input
      </NeedsResponseBadge>
    );
  if (whom?.kind === "other")
    return (
      <Badge
        title={question ? `${whom.title}: ${question}` : whom.title}
        data-testid="needs-other"
        className="border-transparent bg-muted font-normal text-muted-foreground"
      >
        <span className="truncate">{whom.label}</span>
      </Badge>
    );
  return <NeedsResponseBadge title={question} />;
}
