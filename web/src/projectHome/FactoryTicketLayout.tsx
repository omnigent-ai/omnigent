import { useRef, type ReactNode } from "react";
import { ChevronRightIcon, Maximize2Icon, Minimize2Icon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useElementWidth } from "@/hooks/useElementWidth";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

const TWO_COLUMN_MIN_WIDTH_PX = 900;

/** Keeps the main content mounted while properties move into a separate scroll area. */
export function FactoryTicketLayout({
  title,
  titleContent,
  boardHref,
  expanded,
  onExpandedChange,
  onClose,
  properties,
  actions,
  children,
}: {
  title: string;
  titleContent?: ReactNode;
  /** Header buttons before expand and close, such as copying the ticket's link. */
  actions?: ReactNode;
  boardHref: string;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  onClose: () => void;
  properties?: ReactNode;
  children: (twoColumns: boolean) => ReactNode;
}) {
  const panelRef = useRef<HTMLElement>(null);
  const width = useElementWidth(panelRef);
  const twoColumns = expanded && properties !== undefined && width >= TWO_COLUMN_MIN_WIDTH_PX;
  return (
    <section
      ref={panelRef}
      aria-label={title}
      tabIndex={-1}
      data-testid="factory-ticket-panel"
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-[16px] border bg-background outline-none"
    >
      <header className="flex shrink-0 items-center gap-2 border-b px-4 py-3">
        {expanded && (
          <>
            <Link to={boardHref} className="shrink-0 text-sm text-muted-foreground hover:underline">
              Board
            </Link>
            <ChevronRightIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
          </>
        )}
        {titleContent ?? (
          <h2 className="min-w-0 flex-1 truncate font-medium" title={title}>
            {title}
          </h2>
        )}
        {actions}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={expanded ? "Restore ticket panel" : "Expand ticket"}
          title={expanded ? "Restore ticket panel" : "Expand ticket"}
          className="shrink-0 text-muted-foreground"
          onClick={() => onExpandedChange(!expanded)}
        >
          {expanded ? <Minimize2Icon /> : <Maximize2Icon />}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="Close ticket"
          className="shrink-0 text-muted-foreground"
          onClick={onClose}
        >
          <XIcon />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1">
        <div
          data-testid="factory-ticket-main"
          className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain [overflow-anchor:none]"
        >
          <div
            className={cn(
              "mx-auto flex w-full flex-col gap-5 p-4",
              twoColumns ? "max-w-[80ch]" : "max-w-[72ch]",
            )}
          >
            {children(twoColumns)}
          </div>
        </div>
        {twoColumns && (
          <aside
            aria-label="Ticket properties"
            className="w-80 shrink-0 space-y-5 overflow-y-auto overscroll-contain p-4"
          >
            {properties}
          </aside>
        )}
      </div>
    </section>
  );
}
