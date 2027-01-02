import {
  CheckIcon,
  Loader2Icon,
  MessagesSquareIcon,
  MonitorIcon,
  TerminalIcon,
} from "lucide-react";
import { ARIA_MOD_KEY, VIEW_MODE_TOGGLE_KEYS } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { DropdownMenuItem, DropdownMenuSeparator } from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useViewModeToggleHotkey } from "@/hooks/useViewModeToggleHotkey";
import { cn } from "@/lib/utils";
import { availableViewModes, useTerminalFirst } from "./TerminalFirstContext";

const ignoreViewChange = () => {};

/**
 * Header Chat/Terminal switcher for terminal-first sessions. Two icon
 * segments in a shared track show both destinations at once, so the
 * active view is readable at a glance and switching is one click — no
 * menu to open. Status lives in the sidebar; this is purely a view
 * toggle.
 *
 * Self-gates to null when there's nothing to toggle:
 *   - non-terminal-first sessions,
 *   - a rail-opened shell owning the main view (isShellView) — its own
 *     close affordance is the way back to chat.
 *
 * On a desktop-width viewport it renders in the header on every shell — the
 * native iOS bottom pill is retired (AppShell pushes it hidden at boot), so the
 * header is the one placement. On a mobile-width viewport the segmented track
 * is dropped and the switch folds into the header kebab instead (see
 * {@link ViewModeMenuItems}), so the narrow header pill isn't split between a
 * view switch and the "…" menu.
 */
export function ViewModeToggle({
  hotkeyEnabled = true,
  alwaysVisible = false,
  variant = "header",
}: {
  hotkeyEnabled?: boolean;
  alwaysVisible?: boolean;
  /** "pane": the chat pane strip's recessed track, sized to the strip's row. */
  variant?: "header" | "pane";
} = {}) {
  const ctx = useTerminalFirst();
  const isMobile = useIsMobileViewport();
  const views = ctx ? availableViewModes(ctx) : [];
  const switchable = Boolean(ctx && views.length > 1 && !ctx.isShellView);
  useViewModeToggleHotkey({
    enabled: Boolean(hotkeyEnabled && switchable),
    view: ctx?.view ?? "chat",
    views,
    setView: ctx?.setView ?? ignoreViewChange,
  });
  if (!ctx || !switchable) return null;
  // Mobile folds the switch into the header kebab (ViewModeMenuItems).
  if (isMobile && !alwaysVisible) return null;

  const { view, setView, terminalStartingUp } = ctx;
  const terminalLabel = terminalStartingUp ? "Terminal is starting up…" : "Terminal view";

  return (
    <div
      role="group"
      aria-label={
        views.includes("desktop")
          ? "Switch between chat, terminal and desktop"
          : "Switch between chat and terminal"
      }
      data-testid="view-mode-toggle"
      // Two 36×24 segments separated by 2px make a flush 74×24 track.
      // Narrow layouts fold the switch into the header kebab.
      data-variant={variant}
      className={
        variant === "pane"
          ? "view-mode-track flex shrink-0 items-center gap-0.5"
          : views.length > 2
            ? "flex h-6 w-[112px] mobile-app:h-auto mobile-app:w-auto shrink-0 items-center gap-0.5 rounded-[6px] bg-muted p-0 dark:bg-[var(--segmented-trough-bg)]"
            : "flex h-6 w-[74px] mobile-app:h-auto mobile-app:w-auto shrink-0 items-center gap-0.5 rounded-[6px] bg-muted p-0 dark:bg-[var(--segmented-trough-bg)]"
      }
    >
      <ViewModeSegment
        label="Chat view"
        active={view === "chat"}
        onClick={() => setView("chat")}
        testId="view-mode-chat"
        variant={variant}
        componentId="chat.header.view_chat"
      >
        <MessagesSquareIcon className="size-4" />
      </ViewModeSegment>
      {views.includes("terminal") && (
        <ViewModeSegment
          label={terminalLabel}
          active={view === "terminal"}
          onClick={() => setView("terminal")}
          testId="view-mode-terminal"
          variant={variant}
          componentId="chat.header.view_terminal"
        >
          {terminalStartingUp ? (
            <Loader2Icon className="size-4 animate-spin" aria-hidden />
          ) : (
            <TerminalIcon className="size-4" />
          )}
        </ViewModeSegment>
      )}
      {views.includes("desktop") && (
        <ViewModeSegment
          label="Desktop view"
          active={view === "desktop"}
          onClick={() => setView("desktop")}
          testId="view-mode-desktop"
          variant={variant}
          componentId="chat.header.view_desktop"
        >
          <MonitorIcon className="size-4" />
        </ViewModeSegment>
      )}
    </div>
  );
}

/**
 * One segment of the switcher: an icon-only button whose name lives in a
 * tooltip. `aria-pressed` (not a radio) so each segment reads as an
 * independent toggle to AT, matching how it behaves — clicking the active
 * segment is a no-op rather than a selection change.
 */
function ViewModeSegment({
  label,
  active,
  onClick,
  testId,
  componentId,
  variant,
  children,
}: {
  label: string;
  active: boolean;
  onClick: () => void;
  testId: string;
  componentId: string;
  variant: "header" | "pane";
  children: React.ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex">
          <Button
            type="button"
            variant={active ? "secondary" : "ghost"}
            size="icon-xs"
            aria-label={label}
            aria-pressed={active}
            aria-keyshortcuts={`${ARIA_MOD_KEY}+Alt+\\`}
            onClick={onClick}
            data-testid={testId}
            data-active={active ? "" : undefined}
            componentId={componentId}
            className={cn(
              variant === "pane"
                ? "view-mode-segment h-5 w-8 rounded-[5px] border-0 p-0 [&_svg]:size-3.5"
                : "h-6 w-9 mobile-touch-target rounded-[6px] border px-2.5 py-0",
              variant === "pane"
                ? active
                  ? "text-foreground"
                  : "text-muted-foreground hover:bg-transparent hover:text-foreground"
                : active
                  ? "border-border bg-background text-foreground shadow-sm hover:bg-background dark:border-transparent dark:bg-[var(--segmented-active-bg)] dark:hover:bg-[var(--segmented-active-bg)]"
                  : "border-transparent text-muted-foreground hover:bg-transparent hover:text-foreground dark:bg-[var(--segmented-inactive-bg)] dark:hover:bg-[var(--segmented-inactive-bg)]",
            )}
          >
            {children}
          </Button>
        </span>
      </TooltipTrigger>
      {/* Bottom placement: the header sits at top-0, so a top-side tooltip
          would render above the viewport edge and get clipped. */}
      <TooltipContent side="bottom" shortcut={VIEW_MODE_TOGGLE_KEYS}>
        <span>{label}</span>
      </TooltipContent>
    </Tooltip>
  );
}

/**
 * Chat/Terminal switch as dropdown-menu items — the mobile counterpart of the
 * {@link ViewModeToggle} segmented track, folded into the header kebab so the
 * narrow header pill carries one trigger instead of a switch beside the "…"
 * menu. Self-gates to null on the same conditions as the toggle (non
 * terminal-first sessions, and a shell owning the main view). The active view
 * carries a trailing check; a trailing separator sets the switch off from the
 * menu items that follow.
 */
export function ViewModeMenuItems() {
  const ctx = useTerminalFirst();
  const views = ctx ? availableViewModes(ctx) : [];
  if (!ctx || views.length < 2 || ctx.isShellView) return null;

  const { view, setView, terminalStartingUp } = ctx;
  const terminalLabel = terminalStartingUp ? "Terminal (starting up…)" : "Terminal";

  return (
    <>
      <DropdownMenuItem
        className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
        onSelect={() => setView("chat")}
        data-testid="view-mode-menu-chat"
      >
        <MessagesSquareIcon className="size-4" />
        Chat
        {view === "chat" && <CheckIcon className="ml-auto size-4" />}
      </DropdownMenuItem>
      {views.includes("terminal") && (
        <DropdownMenuItem
          className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          onSelect={() => setView("terminal")}
          data-testid="view-mode-menu-terminal"
        >
          {terminalStartingUp ? (
            <Loader2Icon className="size-4 animate-spin" aria-hidden />
          ) : (
            <TerminalIcon className="size-4" />
          )}
          {terminalLabel}
          {view === "terminal" && <CheckIcon className="ml-auto size-4" />}
        </DropdownMenuItem>
      )}
      {views.includes("desktop") && (
        <DropdownMenuItem
          className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          onSelect={() => setView("desktop")}
          data-testid="view-mode-menu-desktop"
        >
          <MonitorIcon className="size-4" />
          Desktop
          {view === "desktop" && <CheckIcon className="ml-auto size-4" />}
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
    </>
  );
}
