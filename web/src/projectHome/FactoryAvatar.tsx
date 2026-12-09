import { forwardRef, type ComponentProps, type ElementRef } from "react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";

/**
 * A person's or role's initials: 20px unless a size class in `className` asks otherwise.
 * Forwards its ref and props, so a tooltip trigger can wrap it.
 */
export const FactoryAvatar = forwardRef<
  ElementRef<typeof Avatar>,
  Omit<ComponentProps<typeof Avatar>, "children" | "size"> & {
    name: string;
    /** What picks the color, so a renamed role keeps it; defaults to the name. */
    colorKey?: string;
  }
>(function FactoryAvatar({ name, colorKey, className, ...props }, ref) {
  return (
    // Not the shared `sm` size: its rules outrank a caller's size and initials classes.
    <Avatar
      aria-hidden
      data-testid="factory-avatar"
      {...props}
      ref={ref}
      size="default"
      className={cn("size-5 after:hidden", className)}
    >
      <AvatarFallback
        className="text-[0.5625rem] font-semibold text-white"
        style={{ backgroundColor: userColor(colorKey ?? name) }}
      >
        {userInitials(name)}
      </AvatarFallback>
    </Avatar>
  );
});
