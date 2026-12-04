import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useCopyLink } from "@/hooks/useCopyLink";
import { ticketNumberLabel } from "@/lib/projectTicketsApi";
import { useRebasePath } from "@/lib/routing";
import { getShareableTicketNumberLink } from "@/lib/shareLink";
import { cn } from "@/lib/utils";

/** A ticket's number as plain text above its title, on a card or a search result. */
export function TicketNumberLabel({
  number,
  className,
}: {
  number: number | null | undefined;
  className?: string;
}) {
  if (number == null) return null;
  return (
    <span
      data-testid="ticket-number"
      className={cn(
        "block text-xs leading-4 font-medium whitespace-nowrap text-muted-foreground tabular-nums",
        className,
      )}
    >
      {ticketNumberLabel(number)}
    </span>
  );
}

/** `&`, `<`, `>` and `"` escaped, so a URL or label sits safely in copied HTML. */
function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/** "T-412" as a link to the ticket's short URL for rich-text targets, and just "T-412" for the rest. */
export function ticketNumberClipboard(number: number, url: string) {
  const label = ticketNumberLabel(number);
  return { html: `<a href="${escapeHtml(url)}">${escapeHtml(label)}</a>`, text: label };
}

/**
 * The open ticket's number. Clicking it copies the number, linked to the ticket for apps that
 * keep formatting, instead of navigating; "Copied" shows for a moment. When the browser blocks
 * the clipboard, a popover offers the link to copy by hand.
 */
export function TicketNumberCopy({ number }: { number: number | null | undefined }) {
  const rebasePath = useRebasePath();
  const { status, copy, reset } = useCopyLink();
  if (number == null) return null;
  const label = ticketNumberLabel(number);
  const url = getShareableTicketNumberLink(number, rebasePath);
  return (
    <Popover open={status === "failed"} onOpenChange={(open) => !open && reset()}>
      <PopoverAnchor asChild>
        <span className="-ml-1 inline-flex items-center gap-1.5 self-start">
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                onClick={() => void copy(ticketNumberClipboard(number, url))}
                data-testid="ticket-number-copy"
                aria-label={`Copy ${label}`}
                className={cn(
                  "inline-flex min-h-6 items-center rounded-sm px-1 text-sm font-medium text-muted-foreground tabular-nums",
                  "hover:text-foreground",
                  "focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background focus-visible:outline-none",
                )}
              >
                {label}
              </button>
            </TooltipTrigger>
            <TooltipContent side="right">{`Copy ${label}`}</TooltipContent>
          </Tooltip>
          {status === "copied" && (
            <span role="status" className="text-xs font-medium text-success">
              Copied
            </span>
          )}
        </span>
      </PopoverAnchor>
      <PopoverContent align="start" className="w-80 space-y-1.5 text-sm" role="status">
        <p className="text-muted-foreground">Couldn&apos;t copy automatically. Copy this link:</p>
        <p className="select-all break-all" data-testid="ticket-number-copy-fallback">
          {url}
        </p>
      </PopoverContent>
    </Popover>
  );
}
