// A ticket's labels and assignee in its properties: readable chips for everyone, and
// for Editors a label editor and an assignee picker. Every change is an ordinary
// ticket edit, so the server keeps deciding who may add a sign-off, `kind` or `risk`.

import { useEffect, useRef, useState, type ReactNode } from "react";
import type { UseMutationResult } from "@tanstack/react-query";
import { CircleCheckIcon, HandIcon, PlusIcon, TagIcon, UserRoundIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Command, CommandItem, CommandList } from "@/components/ui/command";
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
        className={cn(
          "max-w-full leading-none",
          mine && "border-brand-accent/50 bg-brand-accent/10 text-brand-accent",
        )}
      >
        <span className="min-w-0 truncate">{text}</span>
      </Badge>
    );
  }
  if (label.key === ASSIGNEE_LABEL) {
    return (
      <Badge
        variant="secondary"
        data-testid="factory-label-assignee"
        className={cn("max-w-full leading-none", label.removed && "text-muted-foreground")}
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
        className={cn("max-w-full leading-none", APPROVED_TINT)}
      >
        <CircleCheckIcon aria-hidden />
        <span className="truncate">{approvedText(label)}</span>
      </Badge>
    );
  }
  return (
    <Badge
      variant="secondary"
      title={isCommitSha(label.value) ? `${label.key}: ${label.value}` : undefined}
      className="max-w-full leading-none"
    >
      <span className="min-w-0 truncate">{labelText(label)}</span>
    </Badge>
  );
}

/** The ticket's labels as chips: who it needs and who has it first. */
export function TicketLabelChips({
  labels,
  ask,
  viewerId,
  compact = false,
  fullTextTooltips = false,
  children,
}: {
  labels: readonly TicketLabel[];
  ask: TicketAsk | null | undefined;
  viewerId: string | null;
  compact?: boolean;
  /** Only the ticket panel's chips take focus and show their full text, never a card's. */
  fullTextTooltips?: boolean;
  children?: ReactNode;
}) {
  return (
    <span
      className={cn(
        "flex min-w-0 max-w-full flex-wrap items-center",
        compact ? "gap-1" : "gap-1.5",
      )}
    >
      {orderedLabels(labels).map((label) =>
        compact ? (
          <CompactLabel key={label.key} label={label} ask={ask} viewerId={viewerId} />
        ) : !fullTextTooltips ? (
          <LabelChip key={label.key} label={label} ask={ask} viewerId={viewerId} />
        ) : (
          <TooltipProvider key={label.key} delayDuration={0}>
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  tabIndex={0}
                  className={cn(
                    "inline-flex min-w-0 rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    // Leaves room for the "+" button and its gap on a long chip's line.
                    children ? "max-w-[calc(100%-1.875rem)]" : "max-w-full",
                  )}
                >
                  <LabelChip label={label} ask={ask} viewerId={viewerId} />
                </span>
              </TooltipTrigger>
              <TooltipContent
                {...CARD_TOOLTIP_GUARDS}
                className="max-w-72 whitespace-pre-wrap wrap-anywhere"
              >
                {label.value ? `${label.key}: ${label.value}` : label.key}
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
        ),
      )}
      {children}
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

/** Add, replace or remove a ticket's labels; the server checks protected labels. */
const ADD_LABEL_VALUE = "__add_label__";

export function TicketLabelEditor({
  labels,
  write,
}: {
  labels: readonly TicketLabel[];
  write: TicketEditWrite;
}) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const newLabelRef = useRef<HTMLSpanElement | null>(null);
  const returnToNew = useRef(false);
  const [open, setOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [draft, setDraft] = useState({ key: "", value: "" });
  const draftRef = useRef(draft);
  const [selected, setSelected] = useState("");
  const [choices, setChoices] = useState<readonly TicketLabel[]>([]);
  const [problem, setProblem] = useState<string | null>(null);
  const key = draft.key.trim();
  const value = draft.value.trim();
  const sameKey = labels.find((label) => label.key === key);
  const rows = new Map(choices.map((label) => [label.key, label]));
  for (const label of labels) rows.set(label.key, label);

  useEffect(() => {
    if (creating) inputRef.current?.focus();
    else if (returnToNew.current) {
      newLabelRef.current?.closest<HTMLElement>("[role=option]")?.focus();
      returnToNew.current = false;
    }
  }, [creating]);

  function changeDraft(next: typeof draft) {
    draftRef.current = next;
    setDraft(next);
    setProblem(null);
  }
  function cancel() {
    returnToNew.current = true;
    setCreating(false);
    changeDraft({ key: "", value: "" });
  }
  function add() {
    const found =
      labelProblem(labels, key) ??
      (key.length > LABEL_KEY_MAX_CHARS
        ? `Label names can be at most ${LABEL_KEY_MAX_CHARS} characters`
        : value.length > LABEL_VALUE_MAX_CHARS
          ? `Label values can be at most ${LABEL_VALUE_MAX_CHARS} characters`
          : null);
    setProblem(found);
    if (found || write.isPending) return;
    const submitted = draftRef.current;
    write.mutate(labelAddEdit(key, value), {
      onSuccess: () => {
        // Keep edits made while the save was pending.
        if (draftRef.current === submitted) cancel();
      },
    });
  }
  function toggle(label: TicketLabel) {
    if (write.isPending) return;
    setProblem(null);
    setChoices(Array.from(rows.values()));
    write.mutate(
      labels.some((current) => current.key === label.key)
        ? labelRemoveEdit(label.key)
        : label.key === ASSIGNEE_LABEL
          ? assigneeEdit(label.identity_id ? apiRoleId(label.identity_id) : label.value)
          : labelAddEdit(label.key, label.value),
    );
  }
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) {
          setChoices(labels);
          setSelected(labels[0]?.key ?? ADD_LABEL_VALUE);
        } else {
          setCreating(false);
          changeDraft({ key: "", value: "" });
          // A write still in flight keeps its result or refusal visible.
          if (!write.isPending) write.reset();
        }
      }}
    >
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Add or remove labels"
          title="Add or remove labels"
          // Overhangs the 20px chip line by 2px each way, so it centers on the chips.
          className="-my-0.5 shrink-0 text-muted-foreground"
        >
          <PlusIcon />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-80 max-w-[calc(100vw-1rem)] gap-2 p-1"
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement).querySelector<HTMLElement>("[role=option]")?.focus();
        }}
        onEscapeKeyDown={(event) => {
          if (creating) {
            event.preventDefault();
            cancel();
          }
        }}
      >
        <Command
          shouldFilter={false}
          value={selected}
          onValueChange={setSelected}
          onKeyDownCapture={(event) => {
            if (event.nativeEvent.isComposing) return;
            const options = Array.from(
              event.currentTarget.querySelectorAll<HTMLElement>("[role=option]"),
            );
            const activeRow = document.activeElement?.closest<HTMLElement>("[role=option]");
            const index = activeRow ? options.indexOf(activeRow) : -1;
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              event.stopPropagation();
              const step = event.key === "ArrowDown" ? 1 : -1;
              options[(index + step + options.length) % options.length]?.focus();
            } else if (event.key === " " || event.key === "Enter") {
              event.preventDefault();
              event.stopPropagation();
              options[index]?.click();
            }
          }}
        >
          <CommandList aria-label="Labels">
            {Array.from(rows.values()).map((label) => {
              const checked = labels.some((current) => current.key === label.key);
              return (
                <CommandItem
                  key={label.key}
                  value={label.key}
                  tabIndex={0}
                  onFocus={() => setSelected(label.key)}
                  disabled={write.isPending}
                  onSelect={() => toggle(label)}
                  aria-label={label.value ? `${label.key}: ${label.value}` : label.key}
                  aria-checked={checked}
                  className="[&>svg:last-child]:hidden"
                >
                  <Checkbox
                    checked={checked}
                    tabIndex={-1}
                    aria-hidden
                    disabled={write.isPending}
                    onClick={(event) => event.stopPropagation()}
                    onCheckedChange={() => toggle(label)}
                  />
                  <span className="max-w-1/2 shrink-0 whitespace-normal wrap-anywhere font-normal">
                    {label.key}
                  </span>
                  <span
                    title={label.value}
                    className="ml-auto min-w-0 truncate text-muted-foreground"
                  >
                    {label.value}
                  </span>
                </CommandItem>
              );
            })}
            {!creating && (
              <CommandItem
                value={ADD_LABEL_VALUE}
                tabIndex={0}
                onFocus={() => setSelected(ADD_LABEL_VALUE)}
                onSelect={() => setCreating(true)}
                aria-label="+ New label"
                className="[&>svg:last-child]:hidden"
              >
                <PlusIcon />
                <span ref={newLabelRef}>New label</span>
              </CommandItem>
            )}
          </CommandList>
        </Command>
        {creating && (
          <form
            className="flex flex-col gap-2 p-2"
            onSubmit={(event) => {
              event.preventDefault();
              add();
            }}
          >
            <label className="flex flex-col gap-1 text-sm">
              Key
              <Input
                ref={inputRef}
                required
                value={draft.key}
                onChange={(event) => changeDraft({ ...draft, key: event.target.value })}
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              Value
              <Input
                value={draft.value}
                onChange={(event) => changeDraft({ ...draft, value: event.target.value })}
              />
            </label>
            {sameKey && (
              <p className="text-xs text-muted-foreground">Replaces {labelText(sameKey)}</p>
            )}
            <div className="flex gap-2">
              <Button type="submit" size="sm" disabled={!key || write.isPending}>
                Add
              </Button>
              <Button type="button" variant="ghost" size="sm" onClick={cancel}>
                Cancel
              </Button>
            </div>
          </form>
        )}
        <p className="px-2 pb-1 text-xs text-muted-foreground">
          A label with the same name is replaced. Up to {TICKET_LABELS_MAX} labels.
        </p>
        {(problem || write.isError) && (
          <p role="alert" className="px-2 pb-1 text-sm text-destructive">
            {problem ?? writeErrorMessage(write.error)}
          </p>
        )}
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
