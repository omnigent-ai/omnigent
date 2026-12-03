import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";

/** A role or person drawn as a name-colored circle with its initials; the name sits beside it. */
export function FactoryAvatar({
  name,
  colorKey,
  className,
}: {
  name: string;
  /** What picks the color, so a renamed role keeps it; defaults to the name. */
  colorKey?: string;
  className?: string;
}) {
  return (
    <Avatar
      size="sm"
      aria-hidden
      data-testid="factory-avatar"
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
}
