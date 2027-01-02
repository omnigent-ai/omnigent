"use client";

import * as React from "react";
import * as TooltipPrimitive from "radix-ui/tooltip";

import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";
import { CompactKbd } from "@/components/ui/kbd";

type TooltipShortcut = readonly string[] | readonly (readonly string[])[];

function TooltipShortcutKeys({ shortcut }: { shortcut: TooltipShortcut }) {
  const groups = Array.isArray(shortcut[0])
    ? (shortcut as readonly (readonly string[])[])
    : [shortcut as readonly string[]];

  return (
    <span
      aria-hidden="true"
      data-slot="shortcut-keys"
      className="flex items-center gap-0.5 whitespace-nowrap"
    >
      {groups.map((keys, groupIndex) => (
        <React.Fragment key={`${groupIndex}-${keys.join("-")}`}>
          {groupIndex > 0 && <span className="text-muted-foreground/70">+</span>}
          <span className="inline-flex items-center gap-0.5">
            {keys.map((key, keyIndex) => (
              <CompactKbd key={`${keyIndex}-${key}`}>{key}</CompactKbd>
            ))}
          </span>
        </React.Fragment>
      ))}
    </span>
  );
}

function TooltipProvider({
  // Keep incidental pointer movement from flashing tooltips. Callers can still
  // override the delay per provider.
  delayDuration = 1000,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Provider>) {
  return (
    <TooltipPrimitive.Provider
      data-slot="tooltip-provider"
      delayDuration={delayDuration}
      {...props}
    />
  );
}

// Closed content renders no DOM, but it still mounts a portal and two presence state machines,
// which a list of rows pays per tooltip. It mounts once the tooltip first opens instead.
const TooltipOpenedContext = React.createContext(true);

const CancelPendingOpenContext = React.createContext(() => {});

function Tooltip({
  open: openProp,
  defaultOpen = false,
  onOpenChange,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Root>) {
  // Radix reports an uncontrolled open from an effect, a frame late, so the open state lives here.
  const [uncontrolledOpen, setUncontrolledOpen] = React.useState(defaultOpen);
  const open = openProp ?? uncontrolledOpen;
  const [opened, setOpened] = React.useState(open);
  if (open && !opened) setOpened(true);
  const requestedOpen = React.useRef(open);
  const handleOpenChange = React.useCallback(
    (next: boolean) => {
      requestedOpen.current = next;
      if (openProp === undefined) setUncontrolledOpen(next);
      onOpenChange?.(next);
    },
    [openProp, onOpenChange],
  );
  // Radix skips a close while its last rendered state is still closed, so an open that was
  // requested but hasn't rendered yet is taken back here.
  const cancelPendingOpen = React.useCallback(() => {
    if (requestedOpen.current && !open) handleOpenChange(false);
  }, [open, handleOpenChange]);
  return (
    <TooltipOpenedContext.Provider value={opened}>
      <CancelPendingOpenContext.Provider value={cancelPendingOpen}>
        <TooltipPrimitive.Root
          data-slot="tooltip"
          open={open}
          onOpenChange={handleOpenChange}
          {...props}
        />
      </CancelPendingOpenContext.Provider>
    </TooltipOpenedContext.Provider>
  );
}

// Forwards its ref for React 18, so a popover or menu trigger wrapping it with `asChild` can
// anchor to it and give it focus back on close.
const TooltipTrigger = React.forwardRef<
  React.ElementRef<typeof TooltipPrimitive.Trigger>,
  React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Trigger>
>(function TooltipTrigger({ onClick, ...props }, ref) {
  const cancelPendingOpen = React.useContext(CancelPendingOpenContext);
  return (
    <TooltipPrimitive.Trigger
      ref={ref}
      data-slot="tooltip-trigger"
      {...props}
      onClick={(event) => {
        onClick?.(event);
        if (!event.defaultPrevented) cancelPendingOpen();
      }}
    />
  );
});

const TooltipContent = React.forwardRef<
  React.ElementRef<typeof TooltipPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Content> & {
    shortcut?: TooltipShortcut;
  }
>(function TooltipContent({ className, sideOffset = 8, children, shortcut, ...props }, ref) {
  const opened = React.useContext(TooltipOpenedContext);
  if (!opened && !props.forceMount) return null;
  return (
    <TooltipPrimitive.Portal container={getEmbedRoot() ?? undefined}>
      <TooltipPrimitive.Content
        ref={ref}
        data-slot="tooltip-content"
        sideOffset={sideOffset}
        className={cn(
          "menu-surface z-50 inline-flex w-fit max-w-xs origin-(--radix-tooltip-content-transform-origin) items-center gap-1.5 rounded-lg bg-popover px-2 py-1.5 text-sm text-popover-foreground shadow-tooltip has-data-[slot=kbd]:pr-1.5 has-data-[slot=shortcut-keys]:gap-2.5 data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 **:data-[slot=kbd]:relative **:data-[slot=kbd]:isolate **:data-[slot=kbd]:z-50 **:data-[slot=kbd]:rounded-sm data-[state=delayed-open]:animate-in data-[state=delayed-open]:fade-in-0 data-[state=delayed-open]:zoom-in-95 data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95",
          className,
        )}
        {...props}
      >
        {children}
        {shortcut && shortcut.length > 0 && <TooltipShortcutKeys shortcut={shortcut} />}
      </TooltipPrimitive.Content>
    </TooltipPrimitive.Portal>
  );
});

export { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger };
