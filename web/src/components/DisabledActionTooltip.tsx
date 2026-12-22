import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { cn } from "@/lib/utils";

/**
 * Keep hover and focus on a wrapper when the control itself is disabled.
 * The wrapper persists through capability loading so keyboard focus survives.
 */
export function DisabledActionTooltip({
  reason,
  children,
  label,
  className,
  delayDuration,
  openOnClick = false,
  interactive = false,
}: {
  reason?: ReactNode;
  children: ReactNode;
  /** Wraps one native button, handing focus to it when the reason clears. */
  label?: string;
  className?: string;
  /** Hover delay in milliseconds; defaults to the shared tooltip delay. */
  delayDuration?: number;
  openOnClick?: boolean;
  /** Keeps guidance links reachable without replacing the control when its reason clears. */
  interactive?: boolean;
}) {
  const triggerRef = useRef<HTMLSpanElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const contentFocused = useRef(false);
  const suppressFocusOpen = useRef(false);
  const [open, setOpen] = useState(false);
  useLayoutEffect(() => {
    if (!reason) setOpen(false);
    if (!reason && (document.activeElement === triggerRef.current || contentFocused.current)) {
      triggerRef.current
        ?.querySelector<HTMLElement>(
          'button:not(:disabled), [role="menuitem"]:not([aria-disabled="true"])',
        )
        ?.focus();
      contentFocused.current = false;
    }
  }, [reason, label]);

  return (
    <Popover
      open={interactive && !!reason && open}
      onOpenChange={(value) => setOpen(!!reason && value)}
    >
      <TooltipProvider delayDuration={delayDuration}>
        <Tooltip
          open={!interactive && !!reason && open}
          onOpenChange={(value) => {
            if (!interactive) setOpen(!!reason && value);
          }}
        >
          <PopoverAnchor asChild>
            <TooltipTrigger asChild>
              <span
                ref={triggerRef}
                data-disabled-action-trigger=""
                onMouseEnter={() => {
                  if (interactive && reason) setOpen(true);
                }}
                onFocus={() => {
                  if (suppressFocusOpen.current) suppressFocusOpen.current = false;
                  else if (interactive && reason) setOpen(true);
                }}
                aria-haspopup={interactive && reason ? "dialog" : undefined}
                aria-expanded={interactive && reason ? open : undefined}
                role={reason && label ? "group" : "presentation"}
                tabIndex={reason && label ? 0 : undefined}
                aria-label={reason ? label : undefined}
                aria-disabled={reason && label ? true : undefined}
                onClick={
                  openOnClick && reason
                    ? (event) => {
                        event.preventDefault();
                        setOpen(true);
                      }
                    : undefined
                }
                onKeyDown={
                  openOnClick && reason
                    ? (event) => {
                        if (interactive && event.key === "Tab" && !event.shiftKey && open) {
                          const link = contentRef.current?.querySelector<HTMLAnchorElement>("a");
                          if (link) {
                            event.preventDefault();
                            event.stopPropagation();
                            link.focus();
                          }
                        }
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          setOpen(true);
                        }
                      }
                    : undefined
                }
                className={cn(
                  label
                    ? "inline-flex rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    : "block",
                  reason && "[&_[disabled]]:pointer-events-none",
                  className,
                )}
              >
                {children}
              </span>
            </TooltipTrigger>
          </PopoverAnchor>
          {/* While shown, Escape closes the reason before any page shortcut acts on it. */}
          {reason && !interactive && (
            <TooltipContent data-escape-owner={open ? "" : undefined}>{reason}</TooltipContent>
          )}
        </Tooltip>
      </TooltipProvider>
      <PopoverContent
        ref={contentRef}
        aria-label="Automation connection"
        onFocus={() => {
          contentFocused.current = true;
        }}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null))
            contentFocused.current = false;
        }}
        data-disabled-action-content=""
        data-escape-owner={open ? "" : undefined}
        onOpenAutoFocus={(event) => event.preventDefault()}
        onInteractOutside={(event) => {
          if (triggerRef.current?.contains(event.target as Node)) event.preventDefault();
        }}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (contentFocused.current) {
            const control = triggerRef.current;
            suppressFocusOpen.current = true;
            try {
              if (reason && label) control?.focus();
              else
                control
                  ?.querySelector<HTMLElement>('button:not(:disabled), [role="menuitem"]')
                  ?.focus();
            } finally {
              suppressFocusOpen.current = false;
            }
          }
          contentFocused.current = false;
        }}
      >
        {reason}
      </PopoverContent>
    </Popover>
  );
}
