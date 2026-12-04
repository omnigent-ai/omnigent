import { useLayoutEffect, useRef, type ReactNode } from "react";
import { ArrowLeftIcon, ChevronRightIcon, Maximize2Icon, Minimize2Icon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useElementWidth } from "@/hooks/useElementWidth";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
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
  const phone = useIsMobileViewport();
  const width = useElementWidth(panelRef);
  const twoColumns =
    !phone && expanded && properties !== undefined && width >= TWO_COLUMN_MIN_WIDTH_PX;
  useLayoutEffect(() => {
    const active = document.activeElement;
    if (
      active instanceof HTMLElement &&
      panelRef.current?.contains(active) &&
      active.closest("[hidden]")
    ) {
      panelRef.current.focus();
    }
  }, [phone, expanded]);
  return (
    <section
      ref={panelRef}
      aria-label={title}
      tabIndex={-1}
      data-testid="factory-ticket-panel"
      className={cn(
        "flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background outline-none",
        !phone && "rounded-[16px] border",
      )}
    >
      <header className="flex shrink-0 flex-wrap items-center gap-2 border-b px-4 py-3">
        <div hidden={!phone && !expanded} className={cn((phone || expanded) && "contents")}>
          <Link
            to={boardHref}
            className={cn(
              "shrink-0 text-sm text-muted-foreground hover:underline",
              phone && "flex min-h-10 items-center gap-2",
            )}
          >
            {phone && <ArrowLeftIcon aria-hidden className="size-4" />}
            {phone ? "Back to board" : "Board"}
          </Link>
          <ChevronRightIcon
            aria-hidden
            className={cn("size-4 shrink-0 text-muted-foreground", phone && "hidden")}
          />
        </div>
        <div className={cn("min-w-0 flex-1", phone && "order-last basis-full")}>
          {titleContent ?? (
            <h2
              className={cn("min-w-0 font-medium", phone ? "break-words" : "truncate")}
              title={title}
            >
              {title}
            </h2>
          )}
        </div>
        <div
          className={cn("flex shrink-0 items-center gap-1", phone && "ml-auto [&>button]:size-10")}
        >
          {actions}
        </div>
        <Button
          hidden={phone}
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={expanded ? "Restore ticket panel" : "Expand ticket"}
          title={expanded ? "Restore ticket panel" : "Expand ticket"}
          className={cn("shrink-0 text-muted-foreground", phone && "hidden")}
          onClick={() => onExpandedChange(!expanded)}
        >
          {expanded ? <Minimize2Icon /> : <Maximize2Icon />}
        </Button>
        <Button
          hidden={phone}
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="Close ticket"
          className={cn("shrink-0 text-muted-foreground", phone && "hidden")}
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
