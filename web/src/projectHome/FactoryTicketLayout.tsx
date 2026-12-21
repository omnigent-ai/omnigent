import { useCallback, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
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
  footer,
  children,
}: {
  title: string;
  titleContent?: ReactNode;
  /** The editable body heading stays mounted before the ticket properties. */
  heading?: ReactNode;
  /** Header buttons before expand and close, such as copying the ticket's link. */
  actions?: ReactNode;
  footer?: ReactNode;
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
  const [propertyContainer] = useState(() => document.createElement("div"));
  const propertyFocus = useRef<HTMLElement | null>(null);
  const placeProperties = useCallback(
    (target: HTMLDivElement | null) => {
      const active = document.activeElement;
      if (active instanceof HTMLElement && propertyContainer.contains(active))
        propertyFocus.current = active;
      if (!target) return;
      target.appendChild(propertyContainer);
      propertyFocus.current?.focus({ preventScroll: true });
      propertyFocus.current = null;
    },
    [propertyContainer],
  );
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
      {createPortal(
        typeof properties === "function" ? properties(twoColumns) : properties,
        propertyContainer,
      )}
      <div className="flex min-h-0 flex-1">
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <div
            ref={mainRef}
            onScroll={onScroll}
            data-testid="factory-ticket-main"
            className="min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain [overflow-anchor:none]"
          >
            <div
              data-testid="factory-ticket-content"
              className={cn(
                "mx-auto flex w-full flex-col items-start gap-5",
                twoColumns ? "max-w-[80ch] p-6" : "max-w-[72ch] p-4",
              )}
            >
              {heading && <div className="w-full min-w-0">{heading}</div>}
              <div
                hidden={!hasProperties || twoColumns}
                ref={twoColumns ? undefined : placeProperties}
                className="w-full min-w-0 [&>div]:flex [&>div]:flex-col [&>div]:gap-5"
              />
              <div className="flex w-full min-w-0 flex-col gap-5">{children(twoColumns)}</div>
            </div>
          </div>
          {footer && (
            <div data-testid="factory-ticket-footer" className="shrink-0 bg-background">
              <div
                className={cn(
                  "mx-auto w-full pt-2 pb-4",
                  twoColumns ? "max-w-[80ch] px-6" : "max-w-[72ch] px-4",
                )}
              >
                {footer}
              </div>
            </div>
          )}
        </div>
        <div
          hidden={!twoColumns}
          role={twoColumns ? "complementary" : undefined}
          aria-label={twoColumns ? "Ticket properties" : undefined}
          ref={twoColumns ? placeProperties : undefined}
          className={cn(
            "min-h-0 w-80 shrink-0 overflow-y-auto overscroll-contain border-l p-4 [&>div]:flex [&>div]:flex-col [&>div]:gap-5",
            !twoColumns && "hidden",
          )}
        />
      </div>
    </section>
  );
}
