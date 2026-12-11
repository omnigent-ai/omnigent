// A ticket's labels and assignee in its properties: readable chips for everyone, and
// for Editors a label editor and an assignee picker. Every change is an ordinary
// ticket edit, so the server keeps deciding who may add a sign-off, `kind` or `risk`.

import { useId, useState, type FormEvent } from "react";
import type { UseMutationResult } from "@tanstack/react-query";
import { CircleCheckIcon, HandIcon, TagIcon, UserRoundIcon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  LEAD_IDENTITY_ID,
  TICKET_LABELS_MAX,
  writeErrorMessage,
  type IdentityPage,
  type TicketAsk,
  type TicketEdit,
  type TicketLabel,
} from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "./FactoryAvatar";
import { askAudience, askNeedsViewer } from "./factoryTicketDecision";
import {
  APPROVED_LABEL,
  ASSIGNEE_LABEL,
  NEEDS_HUMAN_LABEL,
  apiRoleId,
  approvedText,
  assigneeEdit,
  assigneeIsRole,
  defaultAssigneeRoleId,
  labelAddEdit,
  labelProblem,
  isCommitSha,
  labelRemoveEdit,
  labelText,
  orderedLabels,
  ticketAssignee,
} from "./factoryTicketLabels";

const LABEL_KEY_MAX_CHARS = 64;
const LABEL_VALUE_MAX_CHARS = 256;
/** The picker's value for a ticket with no assignee, which the default role takes. */
const UNASSIGNED = "__unassigned__";
const LABEL_ICONS = new Map<string, typeof TagIcon>([
  [NEEDS_HUMAN_LABEL, HandIcon],
  [ASSIGNEE_LABEL, UserRoundIcon],
  [APPROVED_LABEL, CircleCheckIcon],
]);
/** The approved sign-off's green tint, on cards and in the panel. */
const APPROVED_TINT = "bg-success/15 text-success";

/** A ticket edit the panel runs, which refreshes the ticket and the board when it lands. */
export type TicketEditWrite = UseMutationResult<unknown, Error, TicketEdit>;

/** Who the open ask waits on, as the `needs-human` chip says it. */
function needsChip(
  ask: TicketAsk | null | undefined,
  viewerId: string | null,
): { text: string; mine: boolean } {
  if (!ask) return { text: "Needs a person", mine: false };
  if (askNeedsViewer(ask, viewerId)) return { text: "Needs you", mine: true };
  const audience = askAudience(ask, viewerId);
  if (audience.kind !== "others") return { text: "Needs a person", mine: false };
  const [first, ...rest] = audience.names;
  return { text: rest.length ? `Needs ${first} +${rest.length}` : `Needs ${first}`, mine: false };
}

function LabelChip({
  label,
  ask,
  viewerId,
}: {
  label: TicketLabel;
  ask: TicketAsk | null | undefined;
  viewerId: string | null;
}) {
  if (label.key === NEEDS_HUMAN_LABEL) {
    const { text, mine } = needsChip(ask, viewerId);
    return (
      <Badge
        variant="outline"
        data-testid="factory-label-needs"
        title={label.value || undefined}
        className={cn(mine && "border-brand-accent/50 bg-brand-accent/10 text-brand-accent")}
      >
        {text}
      </Badge>
    );
  }
  if (label.key === ASSIGNEE_LABEL) {
    return (
      <Badge
        variant="secondary"
        data-testid="factory-label-assignee"
        className={cn("max-w-full", label.removed && "text-muted-foreground")}
      >
        {!label.removed && (
          <FactoryAvatar
            name={label.value}
            colorKey={label.identity_id && apiRoleId(label.identity_id)}
            className="-ml-1.5 size-4"
          />
        )}
        <span className="truncate">
          {label.value}
          {label.retired && " (retired)"}
        </span>
      </Badge>
    );
  }
  if (label.key === APPROVED_LABEL) {
    return (
      <Badge
        variant="secondary"
        data-testid="factory-label-approved"
        title={isCommitSha(label.value) ? `Approved at ${label.value}` : undefined}
        className={cn("max-w-full", APPROVED_TINT)}
      >
        <CircleCheckIcon aria-hidden />
        <span className="truncate">{approvedText(label)}</span>
      </Badge>
    );
  }
  // Sign-offs that carry a commit show its short form; the full SHA is on hover.
  return (
    <Badge
      variant="secondary"
      title={isCommitSha(label.value) ? `${label.key}: ${label.value}` : undefined}
      className="max-w-full whitespace-normal break-words"
    >
      {labelText(label)}
    </Badge>
  );
}

/** The ticket's labels as chips: who it needs and who has it first. */
export function TicketLabelChips({
  labels,
  ask,
  viewerId,
  compact = false,
}: {
  labels: readonly TicketLabel[];
  ask: TicketAsk | null | undefined;
  viewerId: string | null;
  compact?: boolean;
}) {
  return (
    <span className={cn("flex min-w-0 flex-wrap", compact ? "gap-1" : "gap-1.5")}>
      {orderedLabels(labels).map((label) =>
        compact ? (
          <CompactLabel key={label.key} label={label} ask={ask} viewerId={viewerId} />
        ) : (
          <LabelChip key={label.key} label={label} ask={ask} viewerId={viewerId} />
        ),
      )}
    </span>
  );
}

const stopAtTooltip = (event: { stopPropagation: () => void }) => event.stopPropagation();

/**
 * A card tooltip's content is portaled, but its React events still bubble to the card: these
 * keep a click from opening the ticket and a press from starting a drag.
 */
export const CARD_TOOLTIP_GUARDS = {
  onPointerDown: stopAtTooltip,
  onMouseDown: stopAtTooltip,
  onTouchStart: stopAtTooltip,
  onClick: stopAtTooltip,
};

/** Each provider keeps an open tooltip from blocking a neighboring label's hover. */
function CompactLabel({
  label,
  ask,
  viewerId,
}: {
  label: TicketLabel;
  ask: TicketAsk | null | undefined;
  viewerId: string | null;
}) {
  let text = `${label.key}${label.value ? `: ${label.value}` : ""}${label.retired ? " (retired)" : ""}`;
  if (label.key === NEEDS_HUMAN_LABEL)
    text = `${needsChip(ask, viewerId).text}${label.value ? `: ${label.value}` : ""}`;
  else if (label.key === APPROVED_LABEL) text = approvedText(label);
  const Icon = LABEL_ICONS.get(label.key) ?? TagIcon;
  return (
    <TooltipProvider delayDuration={0}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            role="img"
            aria-label={text}
            className={cn(
              "inline-flex size-6 shrink-0 items-center justify-center gap-1 rounded-md pointer-coarse:h-auto pointer-coarse:w-auto pointer-coarse:max-w-full pointer-coarse:px-1.5 pointer-coarse:py-1",
              label.key === APPROVED_LABEL ? APPROVED_TINT : "bg-muted/60 text-muted-foreground",
            )}
          >
            <Icon aria-hidden className="size-3.5 shrink-0" />
            <span className="sr-only pointer-coarse:not-sr-only pointer-coarse:min-w-0 pointer-coarse:text-xs pointer-coarse:break-words">
              {text}
            </span>
          </span>
        </TooltipTrigger>
        <TooltipContent
          className="max-w-72 whitespace-pre-wrap wrap-anywhere"
          {...CARD_TOOLTIP_GUARDS}
        >
          {text}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/** Add, replace or remove a ticket's labels (Editor); the server refuses what isn't theirs. */
export function TicketLabelEditor({
  labels,
  write,
}: {
  labels: readonly TicketLabel[];
  write: TicketEditWrite;
}) {
  const formId = useId();
  const [open, setOpen] = useState(false);
  const [key, setKey] = useState("");
  const [value, setValue] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  function add(event: FormEvent) {
    event.preventDefault();
    const found = labelProblem(labels, key);
    setProblem(found);
    if (found || write.isPending) return;
    write.mutate(labelAddEdit(key, value), {
      onSuccess: () => {
        setKey("");
        setValue("");
      },
    });
  }
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) {
          setProblem(null);
          // A write still in flight keeps its state, so its result or refusal still shows.
          if (!write.isPending) write.reset();
        }
      }}
    >
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Edit labels"
          title="Edit labels"
          // Overhangs the 20px chip line by 2px each way, so it centers on the chips.
          className="-my-0.5 text-muted-foreground"
        >
          <TagIcon />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="flex w-80 flex-col gap-3">
        <p className="text-sm font-medium">Labels</p>
        {labels.length > 0 ? (
          <ul aria-label="Current labels" className="flex flex-col gap-1">
            {labels.map((label) => (
              <li key={label.key} className="flex items-center gap-2 text-sm">
                <span className="min-w-0 flex-1 break-words">
                  {label.value ? `${label.key}: ${label.value}` : label.key}
                </span>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={`Remove ${label.key}`}
                  disabled={write.isPending}
                  onClick={() => write.mutate(labelRemoveEdit(label.key))}
                >
                  <XIcon />
                </Button>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-sm text-muted-foreground">No labels yet.</p>
        )}
        <form onSubmit={add} className="flex flex-col gap-2">
          <div className="flex gap-2">
            <Input
              id={`${formId}-key`}
              aria-label="Label"
              placeholder="Label"
              value={key}
              maxLength={LABEL_KEY_MAX_CHARS}
              disabled={write.isPending}
              onChange={(event) => setKey(event.target.value)}
            />
            <Input
              aria-label="Value"
              placeholder="Value (optional)"
              value={value}
              maxLength={LABEL_VALUE_MAX_CHARS}
              disabled={write.isPending}
              onChange={(event) => setValue(event.target.value)}
            />
          </div>
          <p className="text-xs text-muted-foreground">
            A label with the same name is replaced. Up to {TICKET_LABELS_MAX} labels.
          </p>
          {(problem || write.isError) && (
            <p role="alert" className="text-sm text-destructive">
              {problem ?? writeErrorMessage(write.error)}
            </p>
          )}
          <Button type="submit" size="sm" className="self-end" disabled={write.isPending}>
            {write.isPending ? "Saving…" : "Add label"}
          </Button>
        </form>
      </PopoverContent>
    </Popover>
  );
}

/**
 * Picks the role a ticket is assigned to, shown with its avatar. "(default)" leaves it
 * unassigned, for the role that takes unassigned tickets; picking a role assigns it, the
 * default one included. Retired roles aren't offered; a person or removed role still shows.
 */
export function TicketAssigneePicker({
  labels,
  identities,
  canEdit,
  write,
  labelId,
}: {
  labels: readonly TicketLabel[];
  identities: IdentityPage | undefined;
  canEdit: boolean;
  write: TicketEditWrite;
  /** The id of the element that names the picker. */
  labelId: string;
}) {
  const assignee = ticketAssignee(labels);
  const roles = (identities?.data ?? [])
    .filter((role) => role.retired === null)
    .sort(
      (left, right) => Number(right.id === LEAD_IDENTITY_ID) - Number(left.id === LEAD_IDENTITY_ID),
    );
  const defaultRoleId = defaultAssigneeRoleId(identities?.router_identity_id);
  const defaultRole = roles.find((role) => role.id === defaultRoleId);
  const chosen = assignee ? roles.find((role) => assigneeIsRole(assignee, role)) : undefined;
  if (!canEdit || roles.length === 0) {
    return assignee ? (
      <TicketLabelChips labels={[assignee]} ask={null} viewerId={null} />
    ) : (
      <span className="text-muted-foreground">Unassigned</span>
    );
  }
  // Unassigned is its own choice, so a ticket assigned to the default role can be cleared.
  let value = "";
  if (!assignee) value = defaultRole ? UNASSIGNED : "";
  else if (chosen) value = chosen.id;
  let placeholder = "Unassigned";
  if (assignee) placeholder = `${assignee.value}${assignee.retired ? " (retired)" : ""}`;
  const shown = value === UNASSIGNED ? defaultRole : chosen;
  return (
    <span className="flex min-w-0 flex-col gap-1">
      <Select
        value={value}
        disabled={write.isPending}
        onValueChange={(next) => {
          if (next !== value) write.mutate(assigneeEdit(next === UNASSIGNED ? null : next));
        }}
      >
        <SelectTrigger
          aria-labelledby={labelId}
          size="sm"
          data-testid="factory-assignee-picker"
          className="min-w-0"
        >
          {/* Without a matching role, the select shows its placeholder: who has it instead. */}
          <SelectValue placeholder={placeholder}>
            {shown && (
              <span className="flex min-w-0 items-center gap-1.5">
                <FactoryAvatar name={shown.name} colorKey={shown.id} />
                <span className="truncate">
                  {value === UNASSIGNED ? `${shown.name} (default)` : shown.name}
                </span>
              </span>
            )}
          </SelectValue>
        </SelectTrigger>
        <SelectContent position="popper" side="bottom" align="start">
          {defaultRole && (
            <SelectItem value={UNASSIGNED}>
              <span className="flex items-center gap-1.5">
                <FactoryAvatar name={defaultRole.name} colorKey={defaultRole.id} />
                {defaultRole.name} (default)
              </span>
            </SelectItem>
          )}
          {roles.map((role) => (
            <SelectItem key={role.id} value={role.id}>
              <span className="flex items-center gap-1.5">
                <FactoryAvatar name={role.name} colorKey={role.id} />
                {role.name}
              </span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {write.isError && (
        <span role="alert" className="text-sm text-destructive">
          {writeErrorMessage(write.error)}
        </span>
      )}
    </span>
  );
}
