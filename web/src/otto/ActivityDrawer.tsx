// Activity: what Otto did and said behind the scenes, grouped by thread. Each message it
// received says whether Otto told the person and why, and every entry links to the
// session or ticket it's about.
import { useEffect, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { Link } from "@/lib/routing";
import { formatMessageTimestamp, relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import {
  type ActivityEntry,
  type ActivityFilter,
  type ActivityGroup,
  groupActivity,
} from "./activityApi";
import { useOttoActivity } from "./ottoQueries";

const FILTERS: { value: ActivityFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "messages", label: "Messages" },
  { value: "notices", label: "Notices" },
  { value: "actions", label: "Actions" },
];

function isActivityFilter(value: string): value is ActivityFilter {
  return FILTERS.some((filter) => filter.value === value);
}

/** Longer entries start clipped, with "Show all". */
const CLIP_CHARS = 240;

export function entryHeading(entry: ActivityEntry): string {
  switch (entry.kind) {
    case "message_in":
      return entry.counterpart ? `From ${entry.counterpart}` : "Message";
    case "message_out":
      return entry.counterpart ? `To ${entry.counterpart}` : "Sent";
    case "notice":
      return "Delivery notice";
    case "action":
      return "Action";
    case "reminder":
      return "Reminder";
  }
}

export function toldText(told: NonNullable<ActivityEntry["told"]>): string {
  const reason = told.reason ? `: ${told.reason}` : "";
  switch (told.status) {
    case "told":
      return `Told you${reason}`;
    case "not_told":
      return `Didn't tell you${reason}`;
    case "pending":
      return "Not mentioned to you yet";
  }
}

function groupLabel(group: ActivityGroup): string {
  if (group.counterpart) return `Thread with ${group.counterpart}`;
  return entryHeading(group.entries[0]);
}

function EntryRow({ entry }: { entry: ActivityEntry }) {
  const [expanded, setExpanded] = useState(false);
  const long = entry.text.length > CLIP_CHARS;
  return (
    <li className="flex flex-col gap-1 py-2" data-testid="activity-entry">
      <div className="flex items-baseline gap-2 text-sm">
        <span className="font-medium">{entryHeading(entry)}</span>
        <time
          className="text-muted-foreground tabular-nums"
          dateTime={new Date(entry.atMs).toISOString()}
        >
          {formatMessageTimestamp(Math.floor(entry.atMs / 1000))}
        </time>
      </div>
      <p
        className={cn(
          "text-ui whitespace-pre-wrap",
          entry.kind === "notice" && "text-status-red",
          long && !expanded && "line-clamp-3",
        )}
      >
        {entry.text}
      </p>
      {entry.truncated && (
        <p className="text-sm text-muted-foreground">
          Shortened here. The full message is in the session.
        </p>
      )}
      {long && (
        <button
          type="button"
          className="self-start text-sm text-muted-foreground underline underline-offset-3"
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? "Show less" : "Show all"}
        </button>
      )}
      {entry.told && (
        <p className="text-sm text-muted-foreground" data-testid="activity-told">
          {toldText(entry.told)}
        </p>
      )}
      {entry.href && (
        <Button asChild size="xs" variant="outline" className="self-start">
          <Link to={entry.href} componentId="otto.activity.open">
            Open
          </Link>
        </Button>
      )}
    </li>
  );
}

function GroupCard({
  group,
  focused,
  groupRef,
}: {
  group: ActivityGroup;
  focused: boolean;
  groupRef: (node: HTMLElement | null) => void;
}) {
  const label = groupLabel(group);
  return (
    <section
      ref={groupRef}
      aria-label={label}
      className={cn("rounded-xl border border-border px-3 py-2", focused && "ring-2 ring-ring")}
      data-testid="activity-group"
    >
      {group.counterpart && (
        <header className="flex flex-wrap items-baseline gap-2">
          <h3 className="text-ui font-medium">{label}</h3>
          <span className="text-sm text-muted-foreground">
            {`${group.entries.length} · ${relativeTime(group.lastAtMs)}`}
          </span>
          {group.counterpartHref && (
            <Link
              to={group.counterpartHref}
              componentId="otto.activity.thread_session"
              className="ml-auto text-sm text-muted-foreground underline underline-offset-3"
            >
              Open session
            </Link>
          )}
        </header>
      )}
      <ul className="m-0 list-none divide-y divide-border p-0">
        {group.entries.map((entry) => (
          <EntryRow key={entry.id} entry={entry} />
        ))}
      </ul>
    </section>
  );
}

function ActivityList({
  filter,
  focusCounterpart,
}: {
  filter: ActivityFilter;
  focusCounterpart: string | null;
}) {
  const activity = useOttoActivity(filter, true);
  const groups = useMemo(
    () => groupActivity(activity.data?.pages.flatMap((page) => page.entries) ?? []),
    [activity.data],
  );
  const groupNodes = useRef(new Map<string, HTMLElement>());
  const focusedKey = focusCounterpart
    ? (groups.find((group) => group.counterpart === focusCounterpart)?.key ?? null)
    : null;

  useEffect(() => {
    if (focusedKey) groupNodes.current.get(focusedKey)?.scrollIntoView?.({ block: "start" });
  }, [focusedKey]);

  if (activity.isPending) {
    return (
      <p className="text-sm text-muted-foreground" aria-busy="true">
        Loading activity…
      </p>
    );
  }
  if (activity.isError) {
    return (
      <div role="alert" className="flex flex-col items-start gap-2 text-sm">
        <span>Couldn't load Activity.</span>
        <Button size="xs" variant="outline" onClick={() => void activity.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  if (groups.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        {filter === "all"
          ? "Nothing yet. When Otto messages your Leads or acts for you, it shows up here."
          : "Nothing here yet."}
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      {groups.map((group) => (
        <GroupCard
          key={group.key}
          group={group}
          focused={group.key === focusedKey}
          groupRef={(node) => {
            if (node) groupNodes.current.set(group.key, node);
            else groupNodes.current.delete(group.key);
          }}
        />
      ))}
      {activity.hasNextPage && (
        <Button
          size="sm"
          variant="outline"
          className="self-center"
          disabled={activity.isFetchingNextPage}
          onClick={() => void activity.fetchNextPage()}
        >
          {activity.isFetchingNextPage ? "Loading…" : "Load older"}
        </Button>
      )}
    </div>
  );
}

/** Opens from Otto's header, or from a receipt line with that counterpart's thread in view. */
export function ActivityDrawer({
  open,
  onOpenChange,
  focusCounterpart = null,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  focusCounterpart?: string | null;
}) {
  const isMobile = useIsMobileViewport();
  const [filter, setFilter] = useState<ActivityFilter>("all");
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        aria-describedby={undefined}
        data-testid="activity-drawer"
        className={cn(
          "flex max-h-none max-w-none translate-x-0 translate-y-0 flex-col gap-3 overflow-y-auto rounded-none p-4 sm:max-w-none",
          isMobile
            ? "inset-0 h-full"
            : "top-0 right-0 left-auto h-full w-[420px] rounded-l-[30px] sm:max-w-[420px]",
        )}
      >
        <DialogTitle>Activity</DialogTitle>
        <Tabs
          value={filter}
          onValueChange={(value) => {
            if (isActivityFilter(value)) setFilter(value);
          }}
          componentId="otto.activity.filter"
        >
          <TabsList variant="pill" aria-label="Activity filter" className="gap-1">
            {FILTERS.map(({ value, label }) => (
              <TabsTrigger key={value} value={value} className="h-7 flex-none px-3">
                {label}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        {open && <ActivityList filter={filter} focusCounterpart={focusCounterpart} />}
      </DialogContent>
    </Dialog>
  );
}
