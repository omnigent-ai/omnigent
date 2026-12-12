// The Inbox's Pull requests tab: every PR linked to the viewer's sessions, led by the
// ones whose session needs the viewer, each linking to the sessions that opened it.

import { useId } from "react";
import { ChevronDownIcon, ExternalLinkIcon, Loader2Icon, SquarePenIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useInboxPullRequests } from "@/hooks/useInboxPullRequests";
import { useNow } from "@/hooks/useNow";
import type { InboxPullRequest, InboxPullRequestSession } from "@/lib/inboxPullRequestsApi";
import {
  externalPullRequestUrl,
  groupInboxPullRequests,
  listedSessions,
  matchesStateFilter,
  pullRequestHostName,
  pullRequestLocation,
  sessionFollowUp,
  sortInboxPullRequests,
} from "@/lib/inboxPullRequests";
import {
  INBOX_PULL_REQUEST_GROUPINGS,
  INBOX_PULL_REQUEST_NATURAL_DIRECTIONS,
  INBOX_PULL_REQUEST_ORDERS,
  INBOX_PULL_REQUEST_STATE_FILTERS,
  type InboxPullRequestGrouping,
  type InboxPullRequestOrder,
  type InboxPullRequestStateFilter,
  inboxPullRequestDirectionPreference,
  inboxPullRequestGroupingPreference,
  inboxPullRequestIncludeArchivedPreference,
  inboxPullRequestOrderPreference,
  inboxPullRequestSessionPreference,
  inboxPullRequestStateFilterPreference,
} from "@/lib/inboxPullRequestPreferences";
import type { PullRequestListDirection } from "@/lib/pullRequestListPreferences";
import { relativeTime } from "@/lib/relativeTime";
import { Link } from "@/lib/routing";
import { PullRequestLifecycleBadge } from "@/shell/PullRequestLifecycleBadge";
import { UNTITLED_CONVERSATION_LABEL } from "@/shell/sidebarNav";

const STATE_LABELS: Record<InboxPullRequestStateFilter, string> = {
  open: "Open",
  merged: "Merged",
  closed: "Closed",
  all: "All",
};
const GROUPING_LABELS: Record<InboxPullRequestGrouping, string> = {
  follow_up: "Follow-up",
  repository: "Repository",
  session: "Session",
  none: "None",
};
const ORDER_LABELS: Record<InboxPullRequestOrder, string> = {
  waiting: "Waiting time",
  updated: "Updated",
  number: "Number",
  title: "Title",
  repository: "Repository",
};
const DIRECTION_LABELS: Record<PullRequestListDirection, string> = {
  ascending: "Ascending",
  descending: "Descending",
};
const ALL_SESSIONS = "";

function sessionLabel(session: { title: string | null }): string {
  return session.title || UNTITLED_CONVERSATION_LABEL;
}

/** One menu of choices behind a "Label: value" button. */
function ChoiceMenu<Choice extends string>({
  label,
  value,
  choices,
  labels,
  onChange,
  testId,
}: {
  label: string;
  value: Choice;
  choices: readonly Choice[];
  labels: (choice: Choice) => string;
  onChange: (choice: Choice) => void;
  testId: string;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="outline"
          size="xs"
          className="rounded-md border-button-border bg-transparent text-ui text-muted-foreground hover:text-foreground"
          data-testid={testId}
        >
          {label}: <span className="text-foreground">{labels(value)}</span>
          <ChevronDownIcon aria-hidden className="size-3.5" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent>
        <DropdownMenuRadioGroup
          value={value}
          onValueChange={(next) => {
            const choice = choices.find((candidate) => candidate === next);
            if (choice !== undefined) onChange(choice);
          }}
        >
          {choices.map((choice) => (
            <DropdownMenuRadioItem key={choice} value={choice} className="mobile-touch-target">
              {labels(choice)}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function SortMenu({
  order,
  direction,
}: {
  order: InboxPullRequestOrder;
  direction: PullRequestListDirection;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="outline"
          size="xs"
          className="rounded-md border-button-border bg-transparent text-ui text-muted-foreground hover:text-foreground"
          data-testid="inbox-pull-requests-order"
        >
          Sort: <span className="text-foreground">{ORDER_LABELS[order]}</span>
          <ChevronDownIcon aria-hidden className="size-3.5" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent>
        <DropdownMenuRadioGroup
          value={order}
          onValueChange={(next) => {
            const choice = INBOX_PULL_REQUEST_ORDERS.find((candidate) => candidate === next);
            if (choice === undefined) return;
            inboxPullRequestOrderPreference.write(choice);
            // A new order starts in its own natural direction, as the Pull Requests list does.
            inboxPullRequestDirectionPreference.write(
              INBOX_PULL_REQUEST_NATURAL_DIRECTIONS[choice],
            );
          }}
        >
          {INBOX_PULL_REQUEST_ORDERS.map((choice) => (
            <DropdownMenuRadioItem key={choice} value={choice} className="mobile-touch-target">
              {ORDER_LABELS[choice]}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuLabel>Direction</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={direction}
          onValueChange={(next) => {
            if (next === "ascending" || next === "descending") {
              inboxPullRequestDirectionPreference.write(next);
            }
          }}
        >
          {(["ascending", "descending"] as const).map((choice) => (
            <DropdownMenuRadioItem key={choice} value={choice} className="mobile-touch-target">
              {DIRECTION_LABELS[choice]}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** How old the stored state is: it may be stale when the session's host is offline. */
function stateCheckedText(checkedAt: number | null, nowMs: number): string {
  if (checkedAt === null) return "State not checked yet";
  const age = relativeTime(checkedAt * 1000, nowMs);
  return age === "now" ? "State checked just now" : `State checked ${age} ago`;
}

function FollowUpChip({
  pullRequest,
  session,
  nowMs,
}: {
  pullRequest: InboxPullRequest;
  session: InboxPullRequestSession;
  nowMs: number;
}) {
  const followUp = sessionFollowUp(pullRequest, session);
  if (followUp === null) return null;
  if (followUp.kind === "stopped") {
    return (
      <span className="shrink-0 rounded-full bg-status-red/12 px-1.5 text-xs text-status-red">
        Agent stopped
      </span>
    );
  }
  const age = relativeTime(followUp.since * 1000, nowMs);
  return (
    <span className="shrink-0 rounded-full bg-status-gray/12 px-1.5 text-xs text-status-gray">
      {age === "now" || age === "" ? "Idle" : `Idle ${age}`}
    </span>
  );
}

function PullRequestRow({
  pullRequest,
  sessionFilter,
  nowMs,
}: {
  pullRequest: InboxPullRequest;
  sessionFilter: string;
  nowMs: number;
}) {
  const location = pullRequestLocation(pullRequest);
  const external = externalPullRequestUrl(pullRequest.url);
  const host = external ? pullRequestHostName(external) : null;
  const sessions =
    sessionFilter === ALL_SESSIONS
      ? pullRequest.sessions
      : pullRequest.sessions.filter((session) => session.id === sessionFilter);
  return (
    <div
      data-testid="inbox-pull-request"
      data-url={pullRequest.url}
      className="flex flex-col gap-1.5 rounded-xl border border-border p-3"
    >
      <div className="flex min-w-0 items-center gap-2">
        <PullRequestLifecycleBadge
          state={pullRequest.state ?? "Unknown"}
          isDraft={pullRequest.is_draft}
        />
        <span
          data-testid="inbox-pull-request-title"
          className="min-w-0 flex-1 truncate text-ui font-medium"
        >
          {pullRequest.title || pullRequest.url}
        </span>
        {location && (
          <span className="shrink-0 text-sm text-muted-foreground">
            {location.repository}#{location.number}
          </span>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-muted-foreground">
        <span title="When a host last read this pull request's state">
          {stateCheckedText(pullRequest.state_checked_at, nowMs)}
        </span>
        {external && host && (
          <a
            href={external}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 underline-offset-2 hover:underline"
          >
            Open on {host}
            <ExternalLinkIcon aria-hidden className="size-3" />
          </a>
        )}
      </div>
      <ul className="flex flex-col gap-1">
        {sessions.map((session) => (
          <li key={session.id} className="flex min-w-0 items-center gap-1.5 text-sm">
            <SquarePenIcon aria-hidden className="size-3 shrink-0 text-muted-foreground" />
            <Link
              to={`/c/${encodeURIComponent(session.id)}`}
              className="min-w-0 truncate underline-offset-2 hover:underline"
            >
              {sessionLabel(session)}
            </Link>
            {session.archived && (
              <span className="shrink-0 text-xs text-muted-foreground">Archived</span>
            )}
            <FollowUpChip pullRequest={pullRequest} session={session} nowMs={nowMs} />
          </li>
        ))}
      </ul>
    </div>
  );
}

/** The tab's body; mounted only while the tab is selected, so it fetches only then. */
export function InboxPullRequests() {
  const stateFilter = inboxPullRequestStateFilterPreference.use();
  const grouping = inboxPullRequestGroupingPreference.use();
  const order = inboxPullRequestOrderPreference.use();
  const direction = inboxPullRequestDirectionPreference.use();
  const includeArchived = inboxPullRequestIncludeArchivedPreference.use();
  const storedSession = inboxPullRequestSessionPreference.use();
  const archivedId = useId();
  const nowMs = useNow().getTime();
  const query = useInboxPullRequests(includeArchived, true);

  const all = query.pullRequests;
  const sessions = listedSessions(all);
  const sessionFilter = sessions.some((session) => session.id === storedSession)
    ? storedSession
    : ALL_SESSIONS;
  const visible = all.filter(
    (pr) =>
      matchesStateFilter(pr, stateFilter) &&
      (sessionFilter === ALL_SESSIONS || pr.sessions.some((s) => s.id === sessionFilter)),
  );
  const groups = groupInboxPullRequests(
    sortInboxPullRequests(visible, order, direction),
    grouping,
    UNTITLED_CONVERSATION_LABEL,
    sessionFilter === ALL_SESSIONS ? undefined : sessionFilter,
  );
  const sessionChoices = [ALL_SESSIONS, ...sessions.map((session) => session.id)];
  const sessionTitles = new Map(sessions.map((session) => [session.id, sessionLabel(session)]));

  if (query.unsupported) {
    return (
      <p
        data-testid="inbox-pull-requests-unavailable"
        className="py-12 text-ui text-muted-foreground"
      >
        Pull requests aren’t available on this server yet.
      </p>
    );
  }

  return (
    <div className="flex flex-col gap-4" data-testid="inbox-pull-requests">
      <div className="flex flex-wrap items-center gap-2">
        <ChoiceMenu
          label="State"
          value={stateFilter}
          choices={INBOX_PULL_REQUEST_STATE_FILTERS}
          labels={(choice) => STATE_LABELS[choice]}
          onChange={(choice) => inboxPullRequestStateFilterPreference.write(choice)}
          testId="inbox-pull-requests-state"
        />
        <ChoiceMenu
          label="Session"
          value={sessionFilter}
          choices={sessionChoices}
          labels={(choice) =>
            choice === ALL_SESSIONS ? "All sessions" : (sessionTitles.get(choice) ?? choice)
          }
          onChange={(choice) => inboxPullRequestSessionPreference.write(choice)}
          testId="inbox-pull-requests-session"
        />
        <ChoiceMenu
          label="Group"
          value={grouping}
          choices={INBOX_PULL_REQUEST_GROUPINGS}
          labels={(choice) => GROUPING_LABELS[choice]}
          onChange={(choice) => inboxPullRequestGroupingPreference.write(choice)}
          testId="inbox-pull-requests-grouping"
        />
        <SortMenu order={order} direction={direction} />
        <label
          htmlFor={archivedId}
          className="ml-auto flex cursor-pointer items-center gap-2 text-ui text-muted-foreground"
        >
          <Checkbox
            id={archivedId}
            checked={includeArchived}
            onCheckedChange={(checked) =>
              inboxPullRequestIncludeArchivedPreference.write(checked === true)
            }
            componentId="inbox.pull_requests.include_archived"
          />
          Include archived sessions
        </label>
      </div>

      {query.isError && !query.isFetchNextPageError && (
        <div role="alert" className="flex items-center gap-2 text-ui text-destructive">
          Couldn’t load pull requests.
          <Button
            variant="outline"
            size="sm"
            onClick={() => void query.refetch()}
            componentId="inbox.retry_pull_requests"
          >
            Retry
          </Button>
        </div>
      )}

      {query.isPending && !query.isError && (
        <div className="flex items-center gap-2 py-12 text-ui text-muted-foreground">
          <Loader2Icon className="size-4 animate-spin" />
          Loading pull requests…
        </div>
      )}

      {/* Pages still on their way may hold matches, so "none" waits for them. */}
      {query.isSuccess &&
        groups.length === 0 &&
        !query.autoLoading &&
        !query.isFetchingNextPage && (
          <div className="flex flex-col items-center gap-2 py-16 text-center">
            <p className="text-ui font-medium">
              {query.hasNextPage
                ? "No pull requests in the sessions loaded so far"
                : "No pull requests here"}
            </p>
            {(all.length > 0 || !query.hasNextPage) && (
              <p className="text-sm text-muted-foreground">
                {all.length === 0
                  ? "Pull requests your sessions open or link will show up here."
                  : "No pull request matches these filters."}
              </p>
            )}
          </div>
        )}

      {groups.map((group) => (
        <section
          key={group.key}
          aria-label={group.label ?? "Pull requests"}
          className="flex flex-col gap-2"
        >
          {group.label !== null && (
            <h2 className="px-3 py-1.5 text-sm font-normal text-muted-foreground">{group.label}</h2>
          )}
          {group.pullRequests.map((pullRequest) => (
            <PullRequestRow
              key={`${group.key}:${pullRequest.url}`}
              pullRequest={pullRequest}
              sessionFilter={sessionFilter}
              nowMs={nowMs}
            />
          ))}
        </section>
      ))}

      {query.hasNextPage &&
        (query.autoLoading || query.isFetchingNextPage ? (
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2Icon className="size-4 animate-spin" />
            Loading more sessions…
          </div>
        ) : (
          <div className="flex flex-col items-center gap-2 py-2 text-sm text-muted-foreground">
            {query.isFetchNextPageError ? (
              <p role="alert" className="text-destructive">
                Couldn’t load more sessions.
              </p>
            ) : (
              <p>More sessions aren’t loaded yet.</p>
            )}
            <Button
              variant="outline"
              size="sm"
              onClick={() => void query.fetchNextPage()}
              componentId="inbox.load_more_pull_requests"
            >
              Load more
            </Button>
          </div>
        ))}
    </div>
  );
}
