import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
// A Factory project's team beside its board: the Lead and the active roles, each opening
// its session. Editing the team opens the full editor, which keeps its own permissions.

import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useSyncExternalStore,
  type MouseEvent,
} from "react";
import { flushSync } from "react-dom";
import { type Query, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, PinIcon, PinOffIcon, UserPlusIcon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { SessionStateBadge } from "@/components/SessionStateBadge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { Spinner } from "@/components/ui/spinner";
import type { Conversation } from "@/hooks/useConversations";
import { liveSessionDetail } from "@/hooks/useOpenSessionRow";
import { getSessionState, rowSessionState } from "@/hooks/useSessionState";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { isLastingRefusal } from "@/lib/queryRetry";
import { Link } from "@/lib/routing";
import { LIST_ROW_QUERY_ROOTS, type ConversationsInfiniteData } from "@/lib/sessionListCache";
import { AttentionDot } from "./FactoryAttentionBadges";
import {
  FactoryHarnessIcon,
  FactoryHarnessLabel,
  factorySessionHarness,
} from "./FactoryHarnessLabel";
import { FactoryAvatar } from "./FactoryAvatar";
import { TEAM_ROUTING } from "./FactoryTeamDialog";
import { teamMembers, useRefusedTeams } from "./useFactorySessionRole";
import { useFactoryFeature } from "./useFactoryProject";
import { useTicketSessionRow } from "./FactoryTicketRoles";
import { useHosts, type Host } from "@/hooks/useHosts";
import { harnessDisplayName } from "@/lib/agentLabels";
import { formatStatusModelLabel } from "@/lib/composerModelLabel";
import { SessionMetaLine, sessionLocationLabel } from "@/shell/sessionRowMeta";
import { useViewerId } from "@/hooks/useViewerId";
import { useFactoryRolePins } from "@/lib/factoryRolePinPreferences";
import { cn } from "@/lib/utils";

const ROW_CLASS = "flex items-center gap-2 rounded-md px-2 py-2 text-sm";
const ROW_ACTION_CLASS =
  "cursor-pointer hover:bg-muted/50 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none";

// Unchanged pages keep their index across stream deltas and across Team surfaces.
const pageIndexes = new WeakMap<Conversation[], Map<string, Conversation>>();

function indexedRow(rows: Conversation[], sessionId: string) {
  let index = pageIndexes.get(rows);
  if (!index) {
    index = new Map(rows.map((row) => [row.id, row]));
    pageIndexes.set(rows, index);
  }
  return index.get(sessionId);
}

function isSessionList(query: Query) {
  const root = query.queryKey[0];
  return LIST_ROW_QUERY_ROOTS.some((key) => key === root) || root === "pinned-conversations";
}

function findListedRow(query: Query, sessionId: string) {
  if (query.queryKey[0] === "pinned-conversations") {
    const pins = query.state.data as { conversations: Conversation[] } | undefined;
    return pins && indexedRow(pins.conversations, sessionId);
  }
  const list = query.state.data as ConversationsInfiniteData | undefined;
  for (const page of list?.pages ?? []) {
    const row = indexedRow(page.data, sessionId);
    if (row) return row;
  }
  return undefined;
}

/** The latest complete row. A failed list leaves the panel status unknown.
 * The rail can still show a confirmed prompt through a transient failure. */
function teamSession({ lists, details }: TeamCache, sessionId: string, rail = false) {
  let latest: Conversation | undefined;
  let latestRead = -1;
  for (const query of lists) {
    const row = findListedRow(query, sessionId);
    if (!row) continue;
    if (query.state.status !== "success" && (!rail || isLastingRefusal(query.state.error)))
      return null;
    if (
      typeof row.pending_elicitations_count !== "number" ||
      typeof row.background_work_running !== "boolean"
    )
      continue;
    if (query.state.dataUpdatedAt < latestRead) continue;
    latestRead = query.state.dataUpdatedAt;
    latest = row;
  }
  // Without a list row the open panel owns the detail observer and its existing refresh policy.
  if (!rail && !latest) return undefined;
  const query = details.get(sessionId);
  if (!query) return latest;
  const detail = liveSessionDetail(query, latest ? latestRead : undefined);
  if (detail === null || !latest) return detail;
  return fresherRow(latest, detail);
}

interface TeamCache {
  ids: Set<string>;
  lists: Set<Query>;
  details: Map<string, Query>;
}

/** One cache subscription per surface. Only the open panel requests missing rows. */
function useTeamCache<T>(
  roles: ProjectIdentity[] | undefined,
  select: (cache: TeamCache, previous?: T) => T,
) {
  const client = useQueryClient();
  const store = useMemo(() => {
    const ids = new Set<string>();
    for (const member of teamMembers(roles ?? [])) {
      if (member.active_session_id) ids.add(member.active_session_id);
    }
    const cache = client.getQueryCache();
    const sources: TeamCache = { ids, lists: new Set(), details: new Map() };
    const { lists, details } = sources;

    function update(query: Query, removed = false) {
      const [root, id] = query.queryKey;
      if (isSessionList(query)) {
        if (!removed && query.isActive()) lists.add(query);
        else if (!lists.delete(query)) return false;
      } else if (root === "conversation-backfill" && typeof id === "string" && ids.has(id)) {
        if (removed) details.delete(id);
        else details.set(id, query);
      } else return false;
      return true;
    }

    function read(previous?: T) {
      lists.clear();
      details.clear();
      if (ids.size) for (const query of cache.getAll()) update(query);
      return select(sources, previous);
    }
    let snapshot = read();
    function subscribe(changed: () => void) {
      if (!ids.size) return () => undefined;
      // Catch writes between render and subscription, including Strict Mode remounts.
      snapshot = read(snapshot);
      return cache.subscribe(({ query, type }) => {
        if (type === "observerResultsUpdated") return;
        if (
          type === "observerOptionsUpdated" &&
          isSessionList(query) &&
          query.isActive() === lists.has(query)
        )
          return;
        if (!update(query, type === "removed")) return;
        const next = select(sources, snapshot);
        if (next === snapshot) return;
        snapshot = next;
        changed();
      });
    }
    return { subscribe, getSnapshot: () => snapshot };
  }, [client, roles, select]);
  return useSyncExternalStore(store.subscribe, store.getSnapshot);
}

type TeamRows = Map<string, Conversation | null | undefined>;

function fresherRow(listed: Conversation, detail: Conversation | undefined) {
  if (!detail) return listed;
  if (detail.updated_at !== listed.updated_at)
    return detail.updated_at > listed.updated_at ? detail : listed;
  return detail.pending_elicitations_revision !== undefined &&
    listed.pending_elicitations_revision !== undefined &&
    detail.pending_elicitations_revision > listed.pending_elicitations_revision
    ? detail
    : listed;
}

function panelRows(cache: TeamCache, previous?: TeamRows): TeamRows {
  let changed: TeamRows | undefined;
  for (const id of cache.ids) {
    const row = teamSession(cache, id);
    if (previous && previous.get(id) === row) continue;
    changed ??= new Map(previous);
    changed.set(id, row);
  }
  return changed ?? previous ?? new Map();
}

export function useTeamAttention(projectId: string, roles: ProjectIdentity[] | undefined) {
  const featureOn = useFactoryFeature();
  const projects = useMemo(
    () => (featureOn && roles?.length ? [projectId] : []),
    [featureOn, projectId, roles],
  );
  const refused = useRefusedTeams(projects);
  const needsResponse = useCallback(
    (cache: TeamCache) => {
      for (const id of cache.ids) {
        const row = teamSession(cache, id, true);
        if (
          row &&
          (!row.project_id || row.project_id === projectId) &&
          getSessionState(row)?.kind === "awaiting"
        )
          return true;
      }
      return false;
    },
    [projectId],
  );
  return useTeamCache(featureOn && !refused.has(projectId) ? roles : undefined, needsResponse);
}

/**
 * Reuses a listed role session or reads its row as ticket cards do.
 * Undefined means not read yet; null means the read failed or found no session.
 */
function useTeamSessionRow(sessionId: string | null, listed: Conversation | null | undefined) {
  const { query, denied } = useTicketSessionRow(listed === undefined ? sessionId : null);
  if (listed !== undefined) return listed;
  if (denied || (query.isError && query.dataUpdatedAt === 0)) return null;
  return query.data;
}

/** Empty before a read settles; "Unknown" when no readable row is available. */
function teamSessionStatus(row: Conversation | null | undefined): string {
  if (row === null) return "Unknown";
  if (!row) return "";

  const state = rowSessionState(row);
  if (state?.kind === "awaiting") return "Needs response";
  if (state?.kind === "running") return state.background ? "Running in background" : "Running";
  if (state?.kind === "error") return "Failed";
  if (state?.kind === "disconnected") return "Disconnected";
  return row.status === "idle" ? "Idle" : "Unknown";
}

export function FactoryTeamPanel({
  projectId,
  reviewerSetupNeeded,
  reviewStageName,
  focusOnOpen,
  onClose,
  onEditTeam,
  onOpenSession,
}: {
  projectId: string;
  /** Owner-only notice when the project has a review stage and no reviewer. */
  reviewerSetupNeeded: boolean;
  reviewStageName?: string | null;
  /** Whether the person just opened the panel, so its heading takes focus. */
  focusOnOpen: boolean;
  onClose: () => void;
  /** Opens the full editor, on *memberId* or `TEAM_ROUTING` when given. */
  onEditTeam: (memberId?: string) => void;
  /** Opens an active member's session beside the board. */
  onOpenSession: (identity: ProjectIdentity) => void;
}) {
  const featureOn = useFactoryFeature();
  const viewerId = useViewerId();
  const { isPinned, togglePin } = useFactoryRolePins([projectId], viewerId, featureOn);
  const identities = useQuery({
    ...factoryIdentitiesOptions(projectId),
  });
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(focusOnOpen);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  const rows = useTeamCache(identities.data?.data, panelRows);
  const all = identities.data?.data ?? [];
  const { data: hosts, isPending: hostsPending } = useHosts({
    includeSandbox: true,
    enabled: featureOn && all.some((identity) => !identity.retired && identity.active_session_id),
  });
  const hostsById = useMemo(
    () => new Map((hosts ?? []).map((host) => [host.host_id, host])),
    [hosts],
  );
  // Retired roles stay out of the compact session list.
  const members = teamMembers(all);
  const pinnedMembers = featureOn ? members.filter((role) => isPinned(projectId, role)) : [];
  const groups = pinnedMembers.length
    ? [
        { name: "Pinned", members: pinnedMembers },
        { name: "Other roles", members: members.filter((role) => !isPinned(projectId, role)) },
      ]
    : [{ name: null, members }];
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 flex-wrap items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Team
        </h2>
        <Button variant="outline" size="sm" onClick={() => onEditTeam()}>
          <UserPlusIcon />
          Edit team
        </Button>
        <Button size="icon-sm" variant="ghost" aria-label="Close team" onClick={onClose}>
          <XIcon className="size-4" />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-4">
        {identities.isError && (
          <div role="alert" className="flex flex-col items-start gap-2 text-sm">
            <span className="text-muted-foreground">Couldn’t load this project’s team.</span>
            <Button variant="outline" size="sm" onClick={() => void identities.refetch()}>
              Try again
            </Button>
          </div>
        )}
        {identities.isPending && (
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading team" />
        )}
        {reviewerSetupNeeded && (
          <section
            aria-label="Needs attention"
            className="flex items-start gap-2 rounded-md border p-3 text-sm"
          >
            <AttentionDot className="mt-1.5" />
            <p>
              No reviewer —{" "}
              <Button
                variant="link"
                className="h-auto p-0 text-sm"
                onClick={() => onEditTeam(TEAM_ROUTING)}
              >
                Set up a reviewer
              </Button>{" "}
              for tickets in {reviewStageName ? `the ${reviewStageName} stage` : "the review stage"}
            </p>
          </section>
        )}
        {identities.data !== undefined && (
          <ul aria-label="Team members" className="flex flex-col gap-1">
            {groups.flatMap(({ name, members: groupMembers }) => [
              name && groupMembers.length > 0 ? (
                <li key={`heading:${name}`} role="presentation">
                  <h3 className="px-2 pt-2 pb-1 text-xs font-medium text-muted-foreground">
                    {name}
                  </h3>
                </li>
              ) : null,
              ...groupMembers.map((identity) => {
                const pinned = featureOn && isPinned(projectId, identity);
                return (
                  <li key={`member:${identity.id}`} className="group/team-member relative">
                    <TeamMemberRow
                      identity={identity}
                      hasPinButton={featureOn}
                      hostsById={hostsById}
                      hostsPending={hostsPending}
                      listed={
                        identity.active_session_id
                          ? rows.get(identity.active_session_id)
                          : undefined
                      }
                      onOpenInTeam={() => onEditTeam(identity.id)}
                      onOpenSession={() => onOpenSession(identity)}
                    />
                    {featureOn && (
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <Button
                            type="button"
                            size="icon-sm"
                            variant="ghost"
                            disabled={viewerId === null}
                            aria-label={`Pin ${identity.name}`}
                            aria-pressed={pinned}
                            className={cn(
                              "pointer-events-none absolute top-1/2 right-1 -translate-y-1/2 bg-transparent text-muted-foreground opacity-0 transition-opacity hover:bg-transparent aria-expanded:bg-transparent dark:hover:bg-transparent group-hover/team-member:pointer-events-auto group-hover/team-member:opacity-100 group-has-[:focus-visible]/team-member:pointer-events-auto group-has-[:focus-visible]/team-member:opacity-100 focus-visible:pointer-events-auto focus-visible:opacity-100 pointer-coarse:pointer-events-auto pointer-coarse:opacity-100",
                              pinned && "text-foreground",
                            )}
                            onClick={(event) => {
                              const button = event.currentTarget;
                              // Moving a focused row can blur its button.
                              flushSync(() => togglePin(projectId, identity));
                              button.focus({ preventScroll: true });
                            }}
                          >
                            {pinned ? <PinOffIcon aria-hidden /> : <PinIcon aria-hidden />}
                          </Button>
                        </TooltipTrigger>
                        <TooltipContent side="bottom">
                          {pinned ? "Unpin from sidebar" : "Pin to sidebar"}
                        </TooltipContent>
                      </Tooltip>
                    )}
                  </li>
                );
              }),
            ])}
          </ul>
        )}
      </div>
    </div>
  );
}

function environmentLabel(
  session:
    | Pick<
        NonNullable<ProjectIdentity["active_session"]>,
        "host_id" | "sandbox_status" | "is_sandbox"
      >
    | null
    | undefined,
  hostsById: ReadonlyMap<string, Host>,
  hostsPending: boolean,
) {
  if (!session) return "Unknown";
  if (!session.host_id && session.sandbox_status) return `Sandbox (${session.sandbox_status})`;
  if (session.host_id === undefined) return "Unknown";
  if (session.host_id && !hostsById.has(session.host_id)) {
    if (hostsPending) return sessionLocationLabel(session, hostsById);
    return session.is_sandbox ? "Sandbox" : "Remote host";
  }
  if (session.is_sandbox && !session.host_id) return "Sandbox";
  return sessionLocationLabel(session, hostsById);
}

/** An unbound sandbox's live startup label wins over the roster's, both on failure and on retry. */
function liveSandboxStatus(
  rosterStatus: "starting" | "failed" | null | undefined,
  row: { host_id?: string | null; labels?: Record<string, string> | null } | null | undefined,
  isSandbox: boolean | undefined,
) {
  if ((!rosterStatus && !isSandbox) || !row || row.host_id) return rosterStatus;
  const startup = row.labels?.["omnigent.startup"];
  if (startup === "failed") return "failed" as const;
  if (startup === "pending") return "starting" as const;
  return rosterStatus;
}

function TeamMemberRow({
  identity,
  hasPinButton,
  hostsById,
  hostsPending,
  listed,
  onOpenInTeam,
  onOpenSession,
}: {
  identity: ProjectIdentity;
  hasPinButton: boolean;
  hostsById: ReadonlyMap<string, Host>;
  hostsPending: boolean;
  listed: Conversation | null | undefined;
  onOpenInTeam: () => void;
  onOpenSession: () => void;
}) {
  const sessionId = identity.active_session_id;
  const row = useTeamSessionRow(sessionId, listed);
  const status = teamSessionStatus(row);
  const metadataId = useId();
  const summary = identity.active_session;
  const session = summary
    ? {
        ...summary,
        ...(row && Object.hasOwn(row, "host_id") ? { host_id: row.host_id ?? null } : {}),
        sandbox_status: liveSandboxStatus(summary.sandbox_status, row, summary.is_sandbox),
      }
    : row;
  const liveHarness = factorySessionHarness(row);
  const summaryHarness =
    summary?.harness && summary.harness !== "auto" ? { name: "", harness: summary.harness } : null;
  const harness =
    liveHarness?.harness && liveHarness.harness !== "auto"
      ? liveHarness
      : summary
        ? summaryHarness
        : liveHarness?.harness === "auto"
          ? null
          : liveHarness;
  const harnessLabel =
    (harness && harnessDisplayName(harness.harness, harness.name)) ||
    (summary?.harness_uses_agent_default ? "Agent default" : "Unknown");
  const modelLabel =
    formatStatusModelLabel(summary?.model ?? null) ??
    (summary?.model_uses_agent_default ? "Agent default" : null);
  const harnessDescription = modelLabel ? `${harnessLabel} · ${modelLabel}` : harnessLabel;
  const environment = environmentLabel(session, hostsById, hostsPending);
  const showMetadata = hasPinButton && !!sessionId;
  const state = row ? rowSessionState(row) : null;
  const statusId = useId();
  const harnessId = useId();
  const statusClassName = cn(
    "shrink-0",
    hasPinButton &&
      "pointer-fine:group-hover/team-member:opacity-0 pointer-fine:group-has-[:focus-visible]/team-member:opacity-0",
  );
  const rowClassName = cn(
    ROW_CLASS,
    ROW_ACTION_CLASS,
    "min-w-0 w-full",
    hasPinButton && "pointer-coarse:pr-9",
  );
  const name = !hasPinButton ? (
    <>
      <FactoryAvatar name={identity.name} colorKey={identity.id} />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate">{identity.name}</span>
        <span id={harnessId} className="text-xs text-muted-foreground">
          <FactoryHarnessLabel agent={liveHarness} />
        </span>
      </span>
    </>
  ) : (
    <>
      <FactoryAvatar name={identity.name} colorKey={identity.id} />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate">{identity.name}</span>
        {showMetadata && (
          <>
            <span id={metadataId} className="sr-only">
              Harness: {harnessDescription}. Environment: {environment}.
            </span>
            <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground">
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    role="img"
                    aria-label={`Harness: ${harnessDescription}`}
                    className="flex min-w-0"
                  >
                    {/* FactoryHarnessLabel's look, without its native title beside this tooltip. */}
                    <span className="inline-flex min-w-0 items-center gap-1">
                      {harness && <FactoryHarnessIcon agent={harness} className="size-3.5" />}
                      <span className="truncate">{harnessLabel}</span>
                    </span>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom">{harnessDescription}</TooltipContent>
              </Tooltip>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    role="img"
                    aria-label={`Environment: ${environment}`}
                    className="flex shrink-0"
                  >
                    <SessionMetaLine
                      project={null}
                      environment={environment}
                      repo={null}
                      branch={null}
                    />
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom">{environment}</TooltipContent>
              </Tooltip>
            </span>
          </>
        )}
      </span>
    </>
  );
  // With no session to open, the row opens the member in the full editor, where it starts.
  if (!sessionId) {
    return (
      <button
        type="button"
        className={`${rowClassName} text-left`}
        aria-label={identity.name}
        aria-describedby={!hasPinButton && liveHarness ? `${statusId} ${harnessId}` : statusId}
        onClick={onOpenInTeam}
      >
        {name}
        <span
          id={statusId}
          className={
            hasPinButton ? "sr-only" : cn(statusClassName, "text-xs text-muted-foreground")
          }
        >
          No session
        </span>
      </button>
    );
  }
  function openBesideBoard(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
      return;
    event.preventDefault();
    onOpenSession();
  }
  return (
    <Link
      to={`/c/${encodeURIComponent(sessionId)}`}
      className={rowClassName}
      aria-label={identity.name}
      aria-describedby={
        showMetadata
          ? `${metadataId} ${statusId}`
          : !hasPinButton && liveHarness
            ? `${statusId} ${harnessId}`
            : statusId
      }
      title="Open session"
      onClick={openBesideBoard}
    >
      {name}
      {hasPinButton && (
        <span id={statusId} className="sr-only">
          {status}
        </span>
      )}
      {hasPinButton ? (
        state ? (
          <span className={statusClassName}>
            <SessionStateBadge state={state.kind === "running" ? { kind: "running" } : state} />
          </span>
        ) : status === "Unknown" ? (
          <span className={cn(statusClassName, "text-xs text-muted-foreground")}>{status}</span>
        ) : null
      ) : status === "Needs response" ? (
        <Badge
          id={statusId}
          className={cn(
            statusClassName,
            "border-transparent bg-warning/15 text-[#8f5c0a] dark:text-warning",
          )}
        >
          {status}
        </Badge>
      ) : status === "Failed" ? (
        <Badge id={statusId} variant="destructive" className={statusClassName}>
          {status}
        </Badge>
      ) : (
        <span id={statusId} className={cn(statusClassName, "text-xs text-muted-foreground")}>
          {status}
        </span>
      )}
      <ChevronRightIcon
        aria-hidden
        className={cn(statusClassName, "size-4 text-muted-foreground")}
      />
    </Link>
  );
}
