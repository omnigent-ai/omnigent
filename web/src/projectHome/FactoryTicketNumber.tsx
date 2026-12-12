import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { copyLink } from "@/lib/clipboard";
import { cn } from "@/lib/utils";
import { useFactoryTicketLink } from "./useFactoryTicketLink";

/** The optional per-project display number assigned to a Factory ticket. */
export function factoryTicketNumberLabel(number: number | null | undefined): string | null {
  return number == null ? null : `T-${number}`;
}

/** Adds a ticket number without changing the existing text for legacy tickets. */
export function factoryTicketNumberWithFallback(
  number: number | null | undefined,
  fallback: string,
): string {
  const label = factoryTicketNumberLabel(number);
  return label === null ? fallback : `${label} · ${fallback}`;
}

/** A ticket number on a card or reference; legacy tickets render no extra text. */
export function FactoryTicketNumberLabel({
  number,
  className,
}: {
  number: number | null | undefined;
  className?: string;
}) {
  const label = factoryTicketNumberLabel(number);
  if (label === null) return null;
  return (
    <span
      data-testid="factory-ticket-number"
      className={cn(
        "block text-xs leading-4 font-medium whitespace-nowrap text-muted-foreground tabular-nums",
        className,
      )}
    >
      {label}
    </span>
  );
}

/** Copies the open ticket's number with its link for rich-text paste targets. */
export function FactoryTicketNumberCopy({
  number,
  ticketId,
  projectId,
}: {
  number: number | null | undefined;
  ticketId: string;
  projectId: string;
}) {
  const url = useFactoryTicketLink(ticketId, projectId, number);
  const label = factoryTicketNumberLabel(number);
  if (label === null) return null;
  const copyLabel = label;
  function copy() {
    void copyLink(copyLabel, url).then(
      () => toast.success(`${copyLabel} copied`),
      () => toast.error(`Couldn’t copy ${copyLabel}`),
    );
  }
  return (
    <Button
      type="button"
      variant="ghost"
      size="xs"
      componentId="factory_ticket.number_copy"
      aria-label={`Copy ${label}`}
      title={`Copy ${label}`}
      className="-ml-2 self-start text-muted-foreground tabular-nums"
      onClick={copy}
    >
      {label}
    </Button>
  );
}
