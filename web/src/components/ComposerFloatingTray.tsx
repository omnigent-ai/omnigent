import { forwardRef, type ComponentPropsWithoutRef } from "react";

import { cn } from "@/lib/utils";
import { MobileMenuGlassSurface } from "./MobileMenuGlassSurface";

/**
 * Full-width panel floating over the composer card, shared by the slash-command
 * menu and the context-usage tray so the two read as siblings. Callers place it
 * (e.g. ``bottom-full mb-2``) relative to the card.
 */
export const ComposerFloatingTray = forwardRef<HTMLDivElement, ComponentPropsWithoutRef<"div">>(
  function ComposerFloatingTray({ className, children, ...props }, ref) {
    return (
      <div
        ref={ref}
        {...props}
        className={cn(
          "menu-surface mobile-menu-glass absolute right-0 left-0 z-30 w-full rounded-[16px] border border-border bg-popover p-2 shadow-menu",
          className,
        )}
      >
        <MobileMenuGlassSurface />
        {children}
      </div>
    );
  },
);
