import * as React from "react";
import * as HoverCardPrimitive from "radix-ui/hover-card";

import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";

/** How to ask each open hover card to close. */
const openHoverCards = new Set<() => void>();

/**
 * Asks every other open card to close, so moving between triggers never stacks cards: Radix
 * keeps a card open past pointer leave while the page has a text selection. A controlled card
 * may refuse, as one its menu holds open does; it stays tracked and is asked again when the
 * next card opens. Returns a release for when this card closes.
 */
function claimOpenHoverCard(close: () => void): () => void {
  for (const other of [...openHoverCards]) other();
  openHoverCards.add(close);
  return () => {
    openHoverCards.delete(close);
  };
}

/** A hover card; opening one closes any other, so at most one shows at a time. */
function HoverCard({
  open: openProp,
  defaultOpen = false,
  onOpenChange,
  ...props
}: React.ComponentProps<typeof HoverCardPrimitive.Root>) {
  const [uncontrolledOpen, setUncontrolledOpen] = React.useState(defaultOpen);
  const open = openProp ?? uncontrolledOpen;
  const controlled = openProp !== undefined;
  const changeOpen = React.useCallback(
    (next: boolean) => {
      if (!controlled) setUncontrolledOpen(next);
      onOpenChange?.(next);
    },
    [controlled, onOpenChange],
  );
  const latestChangeOpen = React.useRef(changeOpen);
  React.useLayoutEffect(() => {
    latestChangeOpen.current = changeOpen;
  });
  // Before paint, so the card it replaces never shows beside it.
  React.useLayoutEffect(() => {
    if (!open) return;
    return claimOpenHoverCard(() => latestChangeOpen.current(false));
  }, [open]);
  return (
    <HoverCardPrimitive.Root
      data-slot="hover-card"
      open={open}
      onOpenChange={changeOpen}
      {...props}
    />
  );
}

function HoverCardTrigger({ ...props }: React.ComponentProps<typeof HoverCardPrimitive.Trigger>) {
  return <HoverCardPrimitive.Trigger data-slot="hover-card-trigger" {...props} />;
}

function HoverCardContent({
  className,
  align = "center",
  sideOffset = 4,
  ...props
}: React.ComponentProps<typeof HoverCardPrimitive.Content>) {
  return (
    <HoverCardPrimitive.Portal
      data-slot="hover-card-portal"
      container={getEmbedRoot() ?? undefined}
    >
      <HoverCardPrimitive.Content
        data-slot="hover-card-content"
        align={align}
        sideOffset={sideOffset}
        className={cn(
          "z-50 w-64 origin-(--radix-hover-card-content-transform-origin) rounded-lg bg-popover p-2.5 text-ui text-popover-foreground shadow-menu ring-1 ring-foreground/10 outline-hidden duration-100 data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95",
          className,
        )}
        {...props}
      />
    </HoverCardPrimitive.Portal>
  );
}

export { HoverCard, HoverCardTrigger, HoverCardContent };
