import type { ComponentProps, ReactElement, ReactNode } from "react";
import { Avatar, AvatarFallback, AvatarGroupCount } from "@/components/ui/avatar";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { getCurrentAuthorId } from "@/lib/identity";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

/** Circles shown before the overflow `+N` chip collapses the rest. */
const MAX_VISIBLE_AVATARS = 3;

export interface AvatarStackItem {
  id: string;
  /** Listed in the overflow chip's tooltip once this item folds into it. */
  name: string;
  tooltip: ReactNode;
  /** The circle, which must forward its ref and props so its tooltip can anchor to it. */
  avatar: ReactElement;
}

/** A row of avatars with a tooltip each; past three, a `+N` chip folds in the rest. */
export function AvatarStack({
  items,
  more = 0,
  moreLabel,
  overlap = false,
  overflowTestId,
  countClassName,
  className,
  ...props
}: Omit<ComponentProps<"div">, "children"> & {
  items: readonly AvatarStackItem[];
  /** Members counted beyond `items`, such as ones the server didn't list. */
  more?: number;
  /** The overflow tooltip's text for `more`. */
  moreLabel?: string;
  /** Overlap the circles, ringed in the card color, instead of spacing them apart. */
  overlap?: boolean;
  overflowTestId?: string;
  countClassName?: string;
}) {
  const visible = items.slice(0, MAX_VISIBLE_AVATARS);
  const hidden = items.slice(MAX_VISIBLE_AVATARS);
  const count = hidden.length + more;
  if (visible.length === 0 && count === 0) return null;
  const overflowNames = hidden.map((item) => item.name);
  if (more > 0 && moreLabel) overflowNames.push(moreLabel);
  return (
    <div
      {...props}
      className={cn(
        "flex shrink-0 items-center",
        overlap
          ? "-space-x-1.5 *:data-[slot=avatar]:ring-2 *:data-[slot=avatar]:ring-card"
          : "gap-1",
        className,
      )}
    >
      {visible.map((item) => (
        <Tooltip key={item.id}>
          <TooltipTrigger asChild>{item.avatar}</TooltipTrigger>
          <TooltipContent>{item.tooltip}</TooltipContent>
        </Tooltip>
      ))}
      {count > 0 && (
        <Tooltip>
          <TooltipTrigger asChild>
            <AvatarGroupCount
              data-testid={overflowTestId}
              className={cn(overlap && "ring-card", countClassName)}
            >
              +{count}
            </AvatarGroupCount>
          </TooltipTrigger>
          <TooltipContent>{overflowNames.join(", ")}</TooltipContent>
        </Tooltip>
      )}
    </div>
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
