// Otto's row at the top of the sidebar's primary navigation: the mascot, Otto's own
// Needs-you count and a dot for a message the person hasn't read. It counts nothing
// from the Inbox, whose row stays as it is.
import type { MouseEvent } from "react";

import { Button } from "@/components/ui/button";
import { OttoIcon } from "@/components/icons/OttoIcon";
import { Link, useLocation, useRebasePath } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  SIDEBAR_ACTIVE_HIGHLIGHT,
  SIDEBAR_HOVER_HIGHLIGHT,
  SIDEBAR_ROW,
} from "@/shell/sidebarStyles";
import { useOttoEnabled, useOttoStatus } from "./ottoQueries";

export const OTTO_PATH = "/otto";

/** Whether the current route is Otto's page, under the app's mount path. */
export function useIsOttoPage(): boolean {
  const { pathname } = useLocation();
  const rebasePath = useRebasePath();
  return pathname === rebasePath(OTTO_PATH);
}

export function needsYouCountLabel(count: number): string {
  return count === 1 ? "1 item needs you" : `${count} items need you`;
}

export const OTTO_UNREAD_LABEL = "New message from Otto";

export function OttoSidebarNav({
  onNavigate,
}: {
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const enabled = useOttoEnabled();
  const status = useOttoStatus();
  const active = useIsOttoPage();
  if (!enabled) return null;
  const count = status.data?.needsYouCount ?? 0;
  const unread = status.data?.unread === true;
  const working = status.data?.state === "working" || status.data?.state === "starting";
  return (
    <Button
      asChild
      variant="ghost"
      className={cn(
        SIDEBAR_ROW,
        "w-full justify-start border-0 font-normal mobile-touch-target",
        SIDEBAR_HOVER_HIGHLIGHT,
        active && SIDEBAR_ACTIVE_HIGHLIGHT,
      )}
      data-testid="otto-nav"
    >
      <Link
        to={OTTO_PATH}
        onClick={onNavigate}
        componentId="sidebar.otto"
        aria-current={active ? "page" : undefined}
      >
        <OttoIcon className={cn("ui-icon", working && "otto-working")} />
        Otto
        {unread && (
          <span
            role="img"
            aria-label={OTTO_UNREAD_LABEL}
            title={OTTO_UNREAD_LABEL}
            data-testid="otto-unread-dot"
            className={cn(
              "ml-auto size-1.5 shrink-0 rounded-full bg-brand-accent",
              count === 0 && "mr-1",
            )}
          />
        )}
        {count > 0 && (
          <span
            aria-label={needsYouCountLabel(count)}
            title={needsYouCountLabel(count)}
            className={cn(
              "inline-flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[0.75em] font-medium text-[var(--sidebar-active-foreground)] tabular-nums",
              !unread && "ml-auto",
              // The active row already paints the wash; repainting it would double-composite.
              active ? "bg-transparent" : "bg-[var(--sidebar-active)]",
            )}
          >
            {count}
          </span>
        )}
      </Link>
    </Button>
  );
}
