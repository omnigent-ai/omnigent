// A Factory project's team beside its board: the Lead and the active roles, each opening
// its session. Editing the team opens the full editor, which keeps its own permissions.

import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useSyncExternalStore,
  type MouseEvent,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, UserPlusIcon, XIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import type { Conversation } from "@/hooks/useConversations";
import { getSessionState } from "@/hooks/useSessionState";
import { factoryKeys, listIdentities, type ProjectIdentity } from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { latestErrorFromLabels } from "@/lib/sessionError";
import { LIST_ROW_QUERY_ROOTS, type ConversationsInfiniteData } from "@/lib/sessionListCache";
import { AttentionDot } from "./FactoryAttentionBadges";
import { FactoryAvatar } from "./FactoryAvatar";
import { reviewerEmptyStateText, TEAM_ROUTING } from "./FactoryTeamDialog";
import { useTicketSessionRow } from "./FactoryTicketRoles";

const ROW_CLASS = "flex items-center gap-2 rounded-md px-2 py-2 text-sm";
const ROW_ACTION_CLASS =
  "cursor-pointer hover:bg-muted/50 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none";

/**
 * The newest complete row for *sessionId* among the active session lists, as the sidebar
 * shows it: undefined when no active list holds it, null when a list holding it failed.
 */
function useListedSessionRow(sessionId: string | null): Conversation | null | undefined {
  const client = useQueryClient();
  const cache = client.getQueryCache();
  const subscribe = useCallback(
    (onChange: () => void) =>
      cache.subscribe(({ query }) => {
        const root = query.queryKey[0];
        if (LIST_ROW_QUERY_ROOTS.some((key) => key === root) || root === "pinned-conversations") {
          onChange();
        }
      }),
    [cache],
  );
  return useSyncExternalStore(subscribe, () => {
    if (!sessionId) return undefined;
    let latest: Conversation | undefined;
    let latestRead = -1;
    for (const query of cache.getAll()) {
      if (!query.isActive()) continue;
      const root = query.queryKey[0];
      let row: Conversation | undefined;
      if (LIST_ROW_QUERY_ROOTS.some((key) => key === root)) {
        row = (query.state.data as ConversationsInfiniteData | undefined)?.pages
          .flatMap((page) => page.data)
          .find((item) => item.id === sessionId);
      } else if (root === "pinned-conversations") {
        row = (
          query.state.data as { conversations: Conversation[] } | undefined
        )?.conversations.find((item) => item.id === sessionId);
      }
      if (!row) continue;
      if (query.state.status !== "success") return null;
      if (
        typeof row.pending_elicitations_count !== "number" ||
        typeof row.background_work_running !== "boolean"
      )
        continue;
      if (query.state.dataUpdatedAt < latestRead) continue;
      latestRead = query.state.dataUpdatedAt;
      latest = row;
    }
    return latest;
  });
}

/**
 * A role session's status. A loaded session list's row is used when one holds it, with
 * no request; otherwise the session's own row, read and kept current as ticket cards
 * do. Empty until that read settles; "Unknown" when a read fails or finds no session.
 */
function useTeamSessionStatus(sessionId: string | null): string {
  const listed = useListedSessionRow(sessionId);
  const { query, denied } = useTicketSessionRow(listed === undefined ? sessionId : null);
  if (listed === null) return "Unknown";
  let row = listed;
  if (row === undefined) {
    if (denied || (query.isError && query.dataUpdatedAt === 0)) return "Unknown";
    row = query.data ?? undefined;
    if (!row) return "";
  }
  const state = getSessionState(row, latestErrorFromLabels(row.labels, row.host_online));
  if (state?.kind === "awaiting") return "Needs response";
  if (state?.kind === "running") return state.background ? "Running in background" : "Running";
  if (state?.kind === "error") return "Failed";
  if (state?.kind === "disconnected") return "Disconnected";
  return row.status === "idle" ? "Idle" : "Unknown";
}

export function FactoryTeamPanel({
  projectId,
  reviewerSetupNeeded,
  focusOnOpen,
  onClose,
  onEditTeam,
  onOpenSession,
}: {
  projectId: string;
  /** Whether tickets enter review with no reviewer set, which the panel points to fixing. */
  reviewerSetupNeeded: boolean;
  /** Whether the person just opened the panel, so its heading takes focus. */
  focusOnOpen: boolean;
  onClose: () => void;
  /** Opens the full editor, on *memberId* or `TEAM_ROUTING` when given. */
  onEditTeam: (memberId?: string) => void;
  /** Opens an active member's session beside the board. */
  onOpenSession: (identity: ProjectIdentity) => void;
}) {
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
  });
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(focusOnOpen);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  const all = identities.data?.data ?? [];
  // Retired roles start no sessions, so they stay in the full editor only.
  const members = [
    ...all.filter((identity) => identity.is_lead),
    ...all.filter((identity) => !identity.is_lead && !identity.retired),
  ];
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 items-center gap-2 border-b px-4 py-3">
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
            <div className="flex min-w-0 flex-col items-start gap-2">
              <p>
                <span className="font-medium">{reviewerEmptyStateText(true)}.</span>{" "}
                <span className="text-muted-foreground">
                  Reviews won’t be handed off until you pick a reviewer.
                </span>
              </p>
              <Button variant="outline" size="sm" onClick={() => onEditTeam(TEAM_ROUTING)}>
                Choose reviewer
              </Button>
            </div>
          </section>
        )}
        {identities.data !== undefined && (
          <ul aria-label="Team members" className="flex flex-col gap-1">
            {members.map((identity) => (
              <li key={identity.id}>
                <TeamMemberRow
                  identity={identity}
                  onOpenInTeam={() => onEditTeam(identity.id)}
                  onOpenSession={() => onOpenSession(identity)}
                />
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

function TeamMemberRow({
  identity,
  onOpenInTeam,
  onOpenSession,
}: {
  identity: ProjectIdentity;
  onOpenInTeam: () => void;
  onOpenSession: () => void;
}) {
  const sessionId = identity.active_session_id;
  const status = useTeamSessionStatus(sessionId);
  const statusId = useId();
  const name = (
    <>
      <FactoryAvatar name={identity.name} colorKey={identity.id} />
      <span className="min-w-0 flex-1 truncate">{identity.name}</span>
    </>
  );
  // With no session to open, the row opens the member in the full editor, where it starts.
  if (!sessionId) {
    return (
      <button
        type="button"
        className={`${ROW_CLASS} ${ROW_ACTION_CLASS} w-full text-left`}
        onClick={onOpenInTeam}
      >
        {name}
        <span className="shrink-0 text-xs text-muted-foreground">No session</span>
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
      className={`${ROW_CLASS} ${ROW_ACTION_CLASS}`}
      aria-label={identity.name}
      aria-describedby={statusId}
      title="Open session"
      onClick={openBesideBoard}
    >
      {name}
      {status === "Needs response" ? (
        <Badge
          id={statusId}
          className="shrink-0 border-transparent bg-warning/15 text-[#8f5c0a] dark:text-warning"
        >
          {status}
        </Badge>
      ) : (
        <span id={statusId} className="shrink-0 text-xs text-muted-foreground">
          {status}
        </span>
      )}
      <ChevronRightIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
    </Link>
  );
}
