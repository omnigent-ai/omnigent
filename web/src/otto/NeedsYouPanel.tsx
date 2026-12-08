// Needs you: the short list of what the person has to act on. Each item starts with
// what to do, says where it is and how long it has waited, and links straight to it.
import { useState } from "react";
import { ChevronDownIcon, XIcon } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Link } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import type { NeedsYouItem, NeedsYouKind, SnoozeChoice } from "./ottoApi";
import { useNeedsYou, useSetNeedsYouDismissed, useSnoozeNeedsYou } from "./ottoQueries";

/** How many items show before "+N more". */
export const NEEDS_YOU_VISIBLE = 7;

/** How long "Dismissed · Undo" stays up. */
const DISMISS_UNDO_MS = 6000;

const OPEN_LABEL: Record<NeedsYouKind, string> = {
  decision: "Answer",
  approval: "Review",
  blocked: "Reply",
  reminder: "Open",
  flagged: "Open",
  unreachable: "Open",
};

const SNOOZE_CHOICES: { choice: SnoozeChoice; label: string }[] = [
  { choice: "hour", label: "For an hour" },
  { choice: "tomorrow", label: "Until tomorrow" },
  { choice: "next_week", label: "Until next week" },
];

function NeedsYouRow({
  item,
  nowMs,
  onDismiss,
}: {
  item: NeedsYouItem;
  nowMs: number;
  onDismiss: (item: NeedsYouItem) => void;
}) {
  const snooze = useSnoozeNeedsYou();
  const waited = relativeTime(item.waitingSinceMs, nowMs);
  const titleId = `needs-you-${item.id}`;
  return (
    <li
      aria-labelledby={titleId}
      className={cn(
        "flex flex-col gap-1 rounded-[var(--radius-otto-button)] px-3 py-2",
        item.kind === "unreachable" ? "bg-status-red/12" : "hover:bg-muted/60",
      )}
      data-testid="needs-you-item"
    >
      <div className="flex items-start gap-2">
        <span
          aria-hidden
          className={cn(
            "mt-1.5 size-1.5 shrink-0 rounded-full",
            item.kind === "unreachable" ? "bg-status-red" : "bg-status-yellow",
          )}
        />
        <span id={titleId} className="min-w-0 flex-1 text-ui font-medium text-foreground">
          {item.title}
        </span>
        <Button
          size="icon-xs"
          variant="ghost"
          className="-mt-0.5 -mr-1.5 shrink-0 text-muted-foreground"
          aria-label="Dismiss"
          title="Dismiss"
          onClick={() => onDismiss(item)}
        >
          <XIcon aria-hidden className="size-3.5" />
        </Button>
      </div>
      <div className="pl-3.5 text-sm text-muted-foreground">
        {[item.where, waited === "now" ? "just now" : waited].filter(Boolean).join(" · ")}
      </div>
      {item.why && <p className="pl-3.5 text-sm text-muted-foreground">{item.why}</p>}
      <div className="flex flex-wrap gap-1.5 pt-1 pl-3.5">
        {item.href && (
          <Button asChild size="xs" variant="outline">
            <Link to={item.href} componentId="otto.needs_you.open">
              {OPEN_LABEL[item.kind]}
            </Link>
          </Button>
        )}
        {item.kind !== "unreachable" && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button size="xs" variant="ghost" disabled={snooze.isPending}>
                Not now
                <ChevronDownIcon aria-hidden className="size-3" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
              {SNOOZE_CHOICES.map(({ choice, label }) => (
                <DropdownMenuItem
                  key={choice}
                  onSelect={() => snooze.mutate({ itemId: item.id, choice })}
                >
                  {label}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      {snooze.isError && (
        <p role="alert" className="pl-3.5 text-sm text-destructive">
          {snooze.error instanceof ApiError && snooze.error.status === 409
            ? "Too many items are snoozed. Let one come back first."
            : "Couldn't snooze this. Try again."}
        </p>
      )}
    </li>
  );
}

/** What the person dismissed that's still open, behind "Show dismissed (n)". */
function DismissedItems({
  items,
  onBringBack,
}: {
  items: NeedsYouItem[];
  onBringBack: (item: NeedsYouItem) => void;
}) {
  const [open, setOpen] = useState(false);
  if (items.length === 0) return null;
  return (
    <div className="flex flex-col gap-1 px-3 pt-1">
      <Button
        size="xs"
        variant="ghost"
        className="self-start text-muted-foreground"
        aria-expanded={open}
        aria-controls="needs-you-dismissed"
        onClick={() => setOpen((value) => !value)}
      >
        {open ? "Hide dismissed" : `Show dismissed (${items.length})`}
      </Button>
      {open && (
        <ul
          id="needs-you-dismissed"
          aria-label="Dismissed"
          className="m-0 flex list-none flex-col gap-1 p-0"
        >
          {items.map((item) => (
            <li
              key={item.id}
              className="flex items-center gap-2 rounded-[var(--radius-otto-button)] px-2 py-1"
              data-testid="needs-you-dismissed-item"
            >
              <span className="min-w-0 flex-1 text-sm">
                <span className="block truncate text-foreground">{item.title}</span>
                {item.where && (
                  <span className="block truncate text-muted-foreground">{item.where}</span>
                )}
              </span>
              <Button size="xs" variant="outline" onClick={() => onBringBack(item)}>
                Bring back
              </Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function NeedsYouList({ nowMs = Date.now() }: { nowMs?: number }) {
  const needsYou = useNeedsYou();
  const setDismissed = useSetNeedsYouDismissed();
  const [showAll, setShowAll] = useState(false);
  const bringBack = (item: NeedsYouItem) => setDismissed.mutate({ item, dismissed: false });
  // Hidden here, in the count, from Otto, notifications, nudges and the brief; the ask stays open.
  const dismiss = (item: NeedsYouItem) =>
    setDismissed.mutate(
      { item, dismissed: true },
      {
        onSuccess: () => {
          toast("Dismissed", {
            id: `needs-you-dismissed:${item.id}`,
            description: item.title,
            duration: DISMISS_UNDO_MS,
            action: { label: "Undo", onClick: () => bringBack(item) },
          });
        },
      },
    );

  if (needsYou.isPending) {
    return (
      <p className="px-3 py-2 text-sm text-muted-foreground" aria-busy="true">
        Reading your workspace…
      </p>
    );
  }
  if (needsYou.isError) {
    return (
      <div role="alert" className="flex flex-col items-start gap-2 px-3 py-2 text-sm">
        <span>Couldn't load what needs you.</span>
        <Button size="xs" variant="outline" onClick={() => void needsYou.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  const { items, hasMore, dismissed } = needsYou.data;
  const failed = setDismissed.isError && (
    <p role="alert" className="px-3 text-sm text-destructive">
      Couldn't change that. Try again.
    </p>
  );
  if (items.length === 0) {
    return (
      <>
        <p className="px-3 py-2 text-sm text-muted-foreground">Nothing needs you right now.</p>
        {failed}
        <DismissedItems items={dismissed} onBringBack={bringBack} />
      </>
    );
  }
  const visible = showAll ? items : items.slice(0, NEEDS_YOU_VISIBLE);
  const hidden = items.length - visible.length;
  return (
    <>
      <ul className="m-0 flex list-none flex-col gap-1 p-0">
        {visible.map((item) => (
          <NeedsYouRow key={item.id} item={item} nowMs={nowMs} onDismiss={dismiss} />
        ))}
      </ul>
      {hidden > 0 && (
        <Button
          size="xs"
          variant="ghost"
          className="mx-3 self-start"
          onClick={() => setShowAll(true)}
        >
          +{hidden} more
        </Button>
      )}
      {hasMore && hidden === 0 && (
        <p className="px-3 text-sm text-muted-foreground">
          More will show here as you clear these.
        </p>
      )}
      {failed}
      <DismissedItems items={dismissed} onBringBack={bringBack} />
    </>
  );
}

/** The side panel on wide screens. */
export function NeedsYouPanel({ count }: { count: number }) {
  return (
    <aside
      aria-label="Needs you"
      className="flex w-80 shrink-0 flex-col gap-2 overflow-y-auto border-l border-border py-4"
    >
      <h2 className="flex items-center justify-between px-3 text-ui font-medium">
        Needs you
        {count > 0 && <span className="text-muted-foreground tabular-nums">{count}</span>}
      </h2>
      <NeedsYouList />
    </aside>
  );
}
