import type { KeyboardEvent, MouseEvent, ReactNode } from "react";
import { ChevronRightIcon, type LucideIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { SIDEBAR_ROW } from "./sidebarStyles";
import { PromotedNavItemMenu } from "./SidebarPromotedNav";

const HOVER_HIGHLIGHT = "hover:bg-muted hover:text-foreground dark:hover:bg-muted/50";
const ACTIVE_HIGHLIGHT =
  "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)] hover:bg-[var(--sidebar-active)] hover:text-[var(--sidebar-active-foreground)] dark:hover:bg-[var(--sidebar-active)] dark:hover:text-[var(--sidebar-active-foreground)]";

/** A link whose rows under it fold away, as a project folder's sessions do. */
export interface PrimaryNavLinkDisclosure {
  expanded: boolean;
  onToggle: () => void;
  /** Names what the chevron folds, for its tooltip. */
  label: string;
}

export interface PrimaryNavLinkProps {
  /** The row's promoted-nav ID, which Edit sidebar stores to hide it. */
  navItemId: string;
  to: string;
  label: string;
  icon: LucideIcon;
  active: boolean;
  componentId: string;
  testId?: string;
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
  trailing?: ReactNode;
  /**
   * The chevron that folds the rows under the link. Like a project folder's header, the icon
   * turns into it on desktop hover, it trails the label on touch layouts, and Left and Right
   * arrows collapse and expand; a click elsewhere on the link still navigates.
   */
  disclosure?: PrimaryNavLinkDisclosure;
}

export function PrimaryNavLink({
  navItemId,
  to,
  label,
  icon: Icon,
  active,
  componentId,
  testId,
  onClick,
  trailing,
  disclosure,
}: PrimaryNavLinkProps) {
  const iconNode = (
    <Icon
      className={cn(
        "ui-icon",
        active ? "text-[var(--sidebar-active-foreground)]" : "text-muted-foreground",
      )}
    />
  );
  const toggleTitle = disclosure
    ? `${disclosure.expanded ? "Collapse" : "Expand"} ${disclosure.label}`
    : undefined;
  const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
    if (disclosure && (event.target as Element).closest("[data-section-toggle]")) {
      event.preventDefault();
      disclosure.onToggle();
      return;
    }
    onClick?.(event);
  };
  const handleKeyDown = disclosure
    ? (event: KeyboardEvent<HTMLAnchorElement>) => {
        const expands =
          event.key === "ArrowRight" ? true : event.key === "ArrowLeft" ? false : null;
        if (expands === null) return;
        event.preventDefault();
        if (disclosure.expanded !== expands) disclosure.onToggle();
      }
    : undefined;
  return (
    <PromotedNavItemMenu id={navItemId} to={to}>
      <Button
        asChild
        variant="ghost"
        className={cn(
          SIDEBAR_ROW,
          "w-full justify-start border-0 font-normal mobile-touch-target",
          disclosure && "group",
          HOVER_HIGHLIGHT,
          active && ACTIVE_HIGHLIGHT,
        )}
        data-testid={testId}
      >
        <Link
          to={to}
          onClick={handleClick}
          onKeyDown={handleKeyDown}
          componentId={componentId}
          aria-current={active ? "page" : undefined}
          aria-expanded={disclosure?.expanded}
        >
          {disclosure ? (
            <span className="relative flex size-4 shrink-0 items-center justify-center">
              <span className="flex md:transition-opacity md:group-hover:opacity-0 md:group-focus-visible:opacity-0">
                {iconNode}
              </span>
              {/* Only the chevron toggles: on touch layouts, where it is hidden, the icon opens
                Spaces like the rest of the row. */}
              <span
                data-section-toggle
                title={toggleTitle}
                className="absolute inset-0 hidden cursor-default items-center justify-center md:flex"
              >
                <ChevronRightIcon
                  aria-hidden
                  className={cn(
                    "size-3.5 opacity-0 transition-[transform,opacity]",
                    disclosure.expanded && "rotate-90",
                    "md:group-hover:opacity-100 md:group-focus-visible:opacity-100",
                  )}
                />
              </span>
            </span>
          ) : (
            iconNode
          )}
          {label}
          {disclosure && (
            <span
              data-section-toggle
              title={toggleTitle}
              className="flex shrink-0 cursor-default items-center md:hidden"
            >
              <ChevronRightIcon
                aria-hidden
                className={cn("size-3.5 transition-transform", disclosure.expanded && "rotate-90")}
              />
            </span>
          )}
          {trailing}
        </Link>
      </Button>
    </PromotedNavItemMenu>
  );
}
