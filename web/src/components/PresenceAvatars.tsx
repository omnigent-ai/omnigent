import { Fragment, type ComponentProps, type ReactElement, type ReactNode } from "react";
import { Avatar, AvatarFallback, AvatarGroupCount } from "@/components/ui/avatar";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { getCurrentAuthorId } from "@/lib/identity";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

/** Circles shown before the overflow `+N` chip collapses the rest. */
const MAX_VISIBLE_AVATARS = 3;
/** Past this, the overflow chip reads "99+", so it never grows past three characters. */
const MAX_OVERFLOW_COUNT = 99;

export interface AvatarStackItem {
  id: string;
  /** Listed in the overflow chip's tooltip once this item folds into it. */
  name: string;
  /** Its own tooltip, unless the stack has one tooltip for the whole group. */
  tooltip?: ReactNode;
  /** The circle, which must forward its ref and props so a tooltip can anchor to it. */
  avatar: ReactElement;
}

/** A row of avatars; past three, a `+N` chip folds in the rest. */
export function AvatarStack({
  items,
  more = 0,
  tooltip,
  tooltipProps,
  overlap = false,
  overflowTestId,
  countClassName,
  className,
  ...props
}: Omit<ComponentProps<"div">, "children"> & {
  items: readonly AvatarStackItem[];
  /** Members counted beyond `items`, such as ones the server didn't list. */
  more?: number;
  /** One group tooltip instead of per-avatar tooltips; false disables all tooltips. */
  tooltip?: ReactNode;
  /** Props for the group tooltip's content, such as event guards. */
  tooltipProps?: Omit<ComponentProps<typeof TooltipContent>, "children">;
  /** Overlap 20px circles by half, each ringed in the solid card color, instead of spacing them. */
  overlap?: boolean;
  overflowTestId?: string;
  countClassName?: string;
}) {
  const visible = items.slice(0, MAX_VISIBLE_AVATARS);
  const hidden = items.slice(MAX_VISIBLE_AVATARS);
  const count = hidden.length + more;
  if (visible.length === 0 && count === 0) return null;
  const grouped = tooltip !== undefined;
  const withTooltip = (key: string, trigger: ReactElement, content: ReactNode) =>
    grouped ? (
      <Fragment key={key}>{trigger}</Fragment>
    ) : (
      <Tooltip key={key}>
        <TooltipTrigger asChild>{trigger}</TooltipTrigger>
        <TooltipContent>{content}</TooltipContent>
      </Tooltip>
    );
  // A plain element triggers the group tooltip: React 18 drops refs on AvatarGroup.
  const stack = (
    <div
      {...props}
      className={cn(
        "flex shrink-0 items-center",
        overlap
          ? "-space-x-2.5 *:data-[slot=avatar]:ring-2 *:data-[slot=avatar]:ring-card-solid"
          : "gap-1",
        className,
      )}
    >
      {visible.map((item) => withTooltip(item.id, item.avatar, item.tooltip))}
      {count > 0 &&
        withTooltip(
          "more",
          <AvatarGroupCount
            data-testid={overflowTestId}
            // Overlapping circles show through a translucent chip, so it gets the solid card color.
            className={cn(
              overlap && "border border-border bg-card-solid ring-card-solid",
              countClassName,
            )}
          >
            {count > MAX_OVERFLOW_COUNT ? `${MAX_OVERFLOW_COUNT}+` : `+${count}`}
          </AvatarGroupCount>,
          hidden.map((item) => item.name).join(", "),
        )}
    </div>
  );
  if (!grouped || tooltip === false) return stack;
  return (
    <Tooltip>
      <TooltipTrigger asChild>{stack}</TooltipTrigger>
      <TooltipContent {...tooltipProps}>{tooltip}</TooltipContent>
    </Tooltip>
  );
}

/**
 * PresenceAvatars — Google-Docs-style circles for OTHER users currently
 * viewing this session, rendered in the header or mobile session menu.
 *
 * Self-contained: subscribes to `useChatStore.viewers` (replaced
 * wholesale by each `session.presence` SSE event) and filters out the
 * current user, so ChatHeader's prop surface stays untouched. Renders
 * nothing when the user is alone — which is also the single-user-mode
 * behavior, since the server only tracks distinct human identities.
 *
 * Idle viewers (every tab backgrounded) render dimmed/desaturated with
 * an "(idle)" tooltip suffix, mirroring Google Docs' grey-out.
 */
export function PresenceAvatars() {
  const viewers = useChatStore((s) => s.viewers);
  const self = getCurrentAuthorId();
  const others = viewers.filter((viewer) => viewer.userId !== self);
  // Spaced row, not an overlapping stack: with at most 3 circles +
  // an overflow chip, full visibility of each face beats the space
  // savings of AvatarGroup's negative-margin pile-up.
  return (
    <AvatarStack
      className="mr-1"
      data-testid="presence-avatars"
      overflowTestId="presence-overflow"
      countClassName="size-6 text-sm"
      items={others.map((viewer) => ({
        id: viewer.userId,
        name: viewer.userId,
        tooltip: viewer.idle ? `${viewer.userId} (idle)` : viewer.userId,
        avatar: (
          <Avatar
            size="sm"
            data-testid={`presence-avatar-${viewer.userId}`}
            className={cn(viewer.idle && "opacity-40 saturate-50")}
          >
            <AvatarFallback
              className="font-medium text-white"
              style={{ backgroundColor: userColor(viewer.userId) }}
            >
              {userInitials(viewer.userId)}
            </AvatarFallback>
          </Avatar>
        ),
      }))}
    />
  );
}
