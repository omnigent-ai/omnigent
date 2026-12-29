import { useEffect, useRef, useState } from "react";
import { CheckIcon, Icon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
  CommandShortcut,
} from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { writeErrorMessage, type TicketEdit, type Ticket } from "@/lib/factoryApi";
import {
  isEscapeOwnerOpen,
  isFocusInDialogOrMenu,
  isKeyOwningOverlayOpen,
  isTextEntry,
} from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { cn } from "@/lib/utils";
import type { TicketEditWrite } from "./FactoryTicketLabelControls";

export const TICKET_PRIORITY_NAMES = ["No priority", "Urgent", "High", "Medium", "Low"] as const;
type Priority = NonNullable<TicketEdit["priority"]>;

export function isTicketPriority(priority: Ticket["priority"]): priority is Priority {
  return (
    typeof priority === "number" && Number.isInteger(priority) && priority >= 0 && priority <= 4
  );
}

export function TicketPriorityIcon({
  priority,
  className,
}: {
  priority: number;
  className?: string;
}) {
  if (!isTicketPriority(priority)) return null;
  const filledBars = priority >= 2 ? 5 - priority : 0;
  return (
    <Icon
      aria-hidden
      role="img"
      aria-label={TICKET_PRIORITY_NAMES[priority]}
      className={cn(
        "size-3.5 shrink-0",
        priority === 1 ? "text-warning!" : "text-muted-foreground",
        className,
      )}
      iconNode={[]}
    >
      {priority === 0 ? (
        <path d="M4 12h16" strokeDasharray="3 3" />
      ) : priority === 1 ? (
        <>
          <rect x="3" y="3" width="18" height="18" rx="2" fill="currentColor" stroke="none" />
          <path d="M12 7v6m0 4h.01" className="stroke-background" />
        </>
      ) : (
        [8, 13, 18].map((height, index) => (
          <rect
            key={height}
            x={3 + index * 7}
            y={21 - height}
            width="4"
            height={height}
            rx="0.5"
            fill={index < filledBars ? "currentColor" : "none"}
            className={index < filledBars ? undefined : "opacity-30"}
          />
        ))
      )}
    </Icon>
  );
}

export function TicketPriorityPicker({
  ticketId,
  priority,
  canEdit,
  active,
  write,
}: {
  ticketId: string;
  priority: Ticket["priority"];
  canEdit: boolean;
  active: boolean;
  write: TicketEditWrite;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const editable = canEdit && isTicketPriority(priority);
  const shown = open && editable && active;
  if (!active && open) setOpen(false);
  useEffect(() => {
    if (!editable || !active || write.isPending || shown) return;
    function openOnPriorityKey(event: KeyboardEvent) {
      const target = event.target;
      const panel = trigger.current?.closest("[data-testid=factory-ticket-panel]");
      const ticketOwner = panel?.closest("[data-escape-owner]");
      if (
        event.defaultPrevented ||
        event.key.toLowerCase() !== "p" ||
        event.metaKey ||
        event.ctrlKey ||
        event.altKey ||
        event.shiftKey ||
        event.repeat ||
        isImeCompositionKeyEvent({ nativeEvent: event }) ||
        (target instanceof HTMLElement &&
          (target instanceof HTMLInputElement || isTextEntry(target))) ||
        (target instanceof Element &&
          target !== document.body &&
          target !== ticketOwner &&
          !panel?.contains(target) &&
          target
            .closest("[data-ticket-id][aria-current='true']")
            ?.getAttribute("data-ticket-id") !== ticketId) ||
        panel?.closest("[hidden], [inert]") ||
        isKeyOwningOverlayOpen() ||
        isFocusInDialogOrMenu() ||
        document.querySelector('[role="menu"][data-state="open"]') ||
        // Let P work inside its ticket aside; an owner wrapping that aside is exempt too.
        isEscapeOwnerOpen(trigger.current)
      )
        return;
      event.preventDefault();
      setOpen(true);
    }
    window.addEventListener("keydown", openOnPriorityKey);
    return () => window.removeEventListener("keydown", openOnPriorityKey);
  }, [ticketId, editable, active, write.isPending, shown]);

  if (!isTicketPriority(priority)) return null;
  const chip = (
    <>
      <TicketPriorityIcon priority={priority} />
      {TICKET_PRIORITY_NAMES[priority]}
    </>
  );
  if (!canEdit) return <Badge variant="outline">{chip}</Badge>;
  function choose(next: Priority) {
    if (!editable || !active || write.isPending) return;
    setOpen(false);
    write.mutate({ priority: next });
  }
  return (
    <span className="flex min-w-0 flex-col items-start gap-1">
      <Popover
        open={shown}
        onOpenChange={(next) => {
          if (!next || !write.isPending) setOpen(next);
        }}
      >
        <PopoverTrigger asChild>
          <Badge variant="outline" asChild>
            <button
              ref={trigger}
              type="button"
              aria-label={`Priority: ${TICKET_PRIORITY_NAMES[priority]}`}
              aria-keyshortcuts="p"
              disabled={!active}
              aria-disabled={write.isPending || undefined}
              className={cn(
                "cursor-pointer hover:bg-muted disabled:cursor-default disabled:opacity-50",
                write.isPending && "cursor-default opacity-50",
              )}
            >
              {chip}
            </button>
          </Badge>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-64 p-0" aria-label="Change ticket priority">
          <Command
            label="Change priority to…"
            onKeyDownCapture={(event) => {
              if (isImeCompositionKeyEvent(event) || event.metaKey || event.ctrlKey || event.altKey)
                return;
              if (/^[0-4]$/.test(event.key)) {
                event.preventDefault();
                event.stopPropagation();
                choose(Number(event.key) as Priority);
              }
            }}
          >
            <CommandInput placeholder="Change priority to…" aria-label="Change priority to…" />
            <CommandList>
              <CommandEmpty>No priorities found.</CommandEmpty>
              {TICKET_PRIORITY_NAMES.map((name, value) => (
                <CommandItem
                  key={name}
                  value={name}
                  disabled={write.isPending}
                  onSelect={() => choose(value as Priority)}
                >
                  <span aria-hidden>
                    <TicketPriorityIcon priority={value as Priority} />
                  </span>
                  {name}
                  {priority === value && (
                    <>
                      <CheckIcon aria-hidden className="ml-auto size-4" />{" "}
                      <span className="sr-only"> (current)</span>
                    </>
                  )}
                  <CommandShortcut aria-hidden>{value}</CommandShortcut>
                </CommandItem>
              ))}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
      {write.isError && (
        <span role="alert" className="text-sm text-destructive">
          {writeErrorMessage(write.error)}
        </span>
      )}
    </span>
  );
}
