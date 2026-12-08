import { useLayoutEffect, useRef, type ReactNode } from "react";
import { ArrowLeftIcon, ChevronRightIcon, Maximize2Icon, Minimize2Icon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useElementWidth } from "@/hooks/useElementWidth";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { useScrollRestore } from "@/shell/useScrollRestore";

const TWO_COLUMN_MIN_WIDTH_PX = 900;

/** Keeps ticket content and property forms mounted across column changes. */
export function FactoryTicketLayout({
  title,
  titleContent,
  heading,
  boardHref,
  expanded,
  onExpandedChange,
  onClose,
  properties,
  scrollKey,
  restoreScroll = true,
  actions,
  children,
}: {
  title: string;
  titleContent?: ReactNode;
  /** The editable body heading stays mounted before the ticket properties. */
  heading?: ReactNode;
  /** Header buttons before expand and close, such as copying the ticket's link. */
  actions?: ReactNode;
  boardHref: string;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  onClose: () => void;
  properties?: ReactNode | ((twoColumns: boolean) => ReactNode);
  /** Stable ticket identity for restoring its reading position after closing. */
  scrollKey?: string;
  /** Explicit activity navigation takes precedence over a saved reading position. */
  restoreScroll?: boolean;
  children: (twoColumns: boolean) => ReactNode;
}) {
  const panelRef = useRef<HTMLElement>(null);
  const mainRef = useRef<HTMLDivElement>(null);
  const onScroll = useScrollRestore(mainRef, scrollKey ?? null, true, restoreScroll);
  const phone = useIsMobileViewport();
  const width = useElementWidth(panelRef);
  const hasProperties = properties !== undefined;
  const twoColumns = !phone && expanded && hasProperties && width >= TWO_COLUMN_MIN_WIDTH_PX;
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
      data-columns={twoColumns ? "2" : "1"}
      className={cn(
        "group/ticket flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background outline-none",
        !phone && "rounded-[16px] border",
      )}
    >
      <header className="flex shrink-0 flex-wrap items-center gap-2 border-b px-4 py-3">
        <div hidden={!phone && !expanded} className={cn((phone || expanded) && "contents")}>
          <Link
            to={boardHref}
            replace={phone}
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
      <div className="flex min-h-0 flex-1 [container-type:size]">
        <div
          ref={mainRef}
          onScroll={onScroll}
          data-testid="factory-ticket-main"
          className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain [overflow-anchor:none]"
        >
          <div
            data-testid="factory-ticket-content"
            className={cn(
              "mx-auto w-full items-start",
              twoColumns
                ? "grid grid-cols-[minmax(0,1fr)_20rem] grid-rows-[auto_1fr]"
                : "flex max-w-[72ch] flex-col gap-5 p-4",
            )}
          >
            {heading && (
              <div
                className={cn(
                  "w-full min-w-0",
                  twoColumns && "col-start-1 row-start-1 mx-auto max-w-[80ch] px-6 pt-6 pb-5",
                )}
              >
                {heading}
              </div>
            )}
            <div
              hidden={!hasProperties}
              role={twoColumns ? "complementary" : undefined}
              aria-label={twoColumns ? "Ticket properties" : undefined}
              className={cn(
                "w-full min-w-0",
                !hasProperties ? "hidden" : "flex flex-col gap-5",
                twoColumns
                  ? "sticky top-0 col-start-2 row-start-1 row-span-2 max-h-[100cqh] self-start overflow-y-auto overscroll-contain border-l p-4"
                  : "",
              )}
            >
              {typeof properties === "function" ? properties(twoColumns) : properties}
            </div>
            <div
              className={cn(
                "mx-auto w-full min-w-0",
                twoColumns
                  ? "col-start-1 row-start-2 flex max-w-[80ch] flex-col gap-5 px-6 pb-6"
                  : "flex max-w-[72ch] flex-col gap-5",
              )}
            >
              {children(twoColumns)}
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
