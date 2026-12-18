import { PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  FACTORY_NEW_TICKET,
  PROJECT_PANEL_CHAT_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
} from "./projectHomeNavigation";

let lastNewTicketTrigger: HTMLButtonElement | null = null;
export function focusNewTicketTrigger() {
  if (lastNewTicketTrigger?.isConnected) lastNewTicketTrigger.focus();
}

/** Every creation entry point opens the same inline panel and draft. */
export function FactoryNewTicketTrigger({
  appearance = "primary",
  compact = false,
  onOpen,
}: {
  appearance?: "primary" | "secondary" | "lane";
  compact?: boolean;
  onOpen?: () => void;
}) {
  const [search] = useSearchParams();
  const replace = useReplaceSearchParams();
  return (
    <Button
      onClick={(event) => {
        lastNewTicketTrigger = event.currentTarget;
        const next = new URLSearchParams(search);
        next.set(PROJECT_PANEL_TICKET_PARAM, FACTORY_NEW_TICKET);
        next.delete(PROJECT_PANEL_SESSION_PARAM);
        next.delete(PROJECT_PANEL_CHAT_PARAM);
        onOpen?.();
        replace(next);
      }}
      variant={appearance === "lane" ? "ghost" : appearance === "secondary" ? "outline" : "default"}
      size={compact ? "icon" : "sm"}
      className={cn(
        appearance === "lane" && "justify-start text-muted-foreground",
        compact && "justify-center",
      )}
    >
      <PlusIcon /> <span className={compact ? "sr-only" : undefined}>New ticket</span>
    </Button>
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
      appearance={secondary ? "secondary" : "primary"}
    />
  );
}
