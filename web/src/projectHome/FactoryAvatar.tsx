import { forwardRef, type ComponentProps, type ElementRef } from "react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { roleColor, userColor, userInitials } from "@/lib/userBadge";
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { apiRoleId } from "./factoryTicketLabels";

/**
 * A person's or role's initials: 20px unless a size class in `className` asks otherwise.
 * Forwards its ref and props, so a tooltip trigger can wrap it.
 */
export const FactoryAvatar = forwardRef<
  ElementRef<typeof Avatar>,
  Omit<ComponentProps<typeof Avatar>, "children" | "size"> & {
    name: string;
    /** A person’s stable identity for their color; defaults to the name. */
    colorKey?: string;
    /** Overrides colorKey; accepts the stored Lead id as well as its API alias. */
    roleId?: string;
  }
>(function FactoryAvatar({ name, colorKey, roleId, className, ...props }, ref) {
  const identityId = roleId ? apiRoleId(roleId) : null;
  const categorical = identityId !== null && identityId !== LEAD_IDENTITY_ID;
  const color = categorical ? roleColor(identityId) : userColor(identityId ?? colorKey ?? name);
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
        className={cn(
          "text-[0.5625rem] font-semibold",
          categorical ? "text-foreground" : "text-white",
        )}
        style={{
          backgroundColor: categorical
            ? `color-mix(in oklab, ${color} 30%, var(--background))`
            : color,
        }}
      >
        {userInitials(name)}
      </AvatarFallback>
    </Avatar>
  );
});
