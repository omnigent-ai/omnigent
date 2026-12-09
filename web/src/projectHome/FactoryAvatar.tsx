import { forwardRef, type ComponentProps, type ElementRef } from "react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";

/** Forwards its ref and props, so a tooltip trigger can wrap it. */
export const FactoryAvatar = forwardRef<
  ElementRef<typeof Avatar>,
  Omit<ComponentProps<typeof Avatar>, "children" | "size"> & {
    name: string;
    /** What picks the color, so a renamed role keeps it; defaults to the name. */
    colorKey?: string;
    /** 20px with small initials; otherwise the shared Avatar's `sm` size holds it at 24px. */
    small?: boolean;
  }
>(function FactoryAvatar({ name, colorKey, small = false, className, ...props }, ref) {
  return (
    <Avatar
      aria-hidden
      data-testid="factory-avatar"
      {...props}
      ref={ref}
      size={small ? "default" : "sm"}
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
