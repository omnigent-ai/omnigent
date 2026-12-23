import { PlusIcon } from "lucide-react";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  FACTORY_NEW_TICKET,
  PROJECT_PANEL_CHAT_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
} from "./projectHomeNavigation";

let lastNewTicketTrigger: HTMLElement | null = null;
export function focusNewTicketTrigger() {
  if (lastNewTicketTrigger?.isConnected) lastNewTicketTrigger.focus();
}

/** Every creation entry point opens the same inline panel and draft. */
export function FactoryNewTicketTrigger({
  appearance = "primary",
  compact = false,
  collapseBelowXl = false,
  onOpen,
  menuItemClassName,
  focusReturnRef,
}: {
  appearance?: "primary" | "secondary" | "lane";
  compact?: boolean;
  collapseBelowXl?: boolean;
  onOpen?: () => void;
  menuItemClassName?: string;
  focusReturnRef?: { readonly current: HTMLElement | null };
}) {
  const [search] = useSearchParams();
  const replace = useReplaceSearchParams();
  function openTicket(trigger: HTMLElement) {
    lastNewTicketTrigger = focusReturnRef?.current ?? trigger;
    const next = new URLSearchParams(search);
    next.set(PROJECT_PANEL_TICKET_PARAM, FACTORY_NEW_TICKET);
    next.delete(PROJECT_PANEL_SESSION_PARAM);
    next.delete(PROJECT_PANEL_CHAT_PARAM);
    onOpen?.();
    replace(next);
  }
  if (menuItemClassName !== undefined) {
    return (
      <DropdownMenuItem
        className={menuItemClassName}
        onSelect={(event) => openTicket(event.currentTarget as HTMLElement)}
      >
        <PlusIcon /> New ticket
      </DropdownMenuItem>
    );
  }
  const trigger = (
    <Button
      aria-label="New ticket"
      onClick={(event) => openTicket(event.currentTarget)}
      variant={appearance === "lane" ? "ghost" : appearance === "secondary" ? "outline" : "default"}
      size={compact ? "icon" : "sm"}
      className={cn(
        appearance === "lane" && "justify-start text-muted-foreground",
        compact && "justify-center",
        collapseBelowXl && "w-7 px-0 xl:@3xl/project-header:w-auto xl:@3xl/project-header:px-2.5",
      )}
    >
      <PlusIcon />{" "}
      <span
        className={
          compact ? "sr-only" : collapseBelowXl ? "hidden xl:@3xl/project-header:inline" : undefined
        }
      >
        New ticket
      </span>
    </Button>
  );
  return collapseBelowXl ? (
    <Tooltip>
      <TooltipTrigger asChild>{trigger}</TooltipTrigger>
      <TooltipContent side="bottom">New ticket</TooltipContent>
    </Tooltip>
  ) : (
    trigger
  );
}

export function FactoryProjectActions({
  onNewTicket,
  compact = false,
  secondary = false,
}: {
  projectId: string;
  onNewTicket?: () => void;
  compact?: boolean;
  secondary?: boolean;
}) {
  return (
    <FactoryNewTicketTrigger
      onOpen={onNewTicket}
      compact={compact}
      collapseBelowXl={!compact}
      appearance={secondary ? "secondary" : "primary"}
    />
  );
}
