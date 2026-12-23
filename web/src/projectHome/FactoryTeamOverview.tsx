import { useId, useMemo } from "react";
import { Badge } from "@/components/ui/badge";
import { useHosts, type Host } from "@/hooks/useHosts";
import type { Conversation } from "@/hooks/useConversations";
import { rowSessionState, type SessionState } from "@/hooks/useSessionState";
import { useTicketSessionRow } from "./FactoryTicketRoles";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { sessionLocationLabel } from "@/shell/sessionRowMeta";
import { teamMembers } from "./useFactorySessionRole";

/** Shared status wording for the compact team list and the roster overview. */
export function teamSessionStatusLabel(
  state: SessionState | null,
  status: string | undefined,
): string {
  if (state?.kind === "awaiting") return "Needs response";
  if (state?.kind === "running") return state.background ? "Running in background" : "Running";
  if (state?.kind === "error") return "Failed";
  if (state?.kind === "disconnected") return "Disconnected";
  return status === "idle" ? "Idle" : "Unknown";
}

/**
 * A role session's status. A loaded session list's row is used when one holds it, with
 * no request; otherwise the session's own row, read and kept current as ticket cards
 * do. Empty until that read settles; "Unknown" when a read fails or finds no session.
 */
export function useTeamSessionStatus(
  sessionId: string | null,
  listed: Conversation | null | undefined,
) {
  const { query, denied } = useTicketSessionRow(listed === undefined ? sessionId : null);
  if (listed === null) return { status: "Unknown", row: undefined };
  let row = listed;
  if (row === undefined) {
    if (denied || (query.isError && query.dataUpdatedAt === 0))
      return { status: "Unknown", row: undefined };
    row = query.data ?? undefined;
    if (!row) return { status: "", row };
  }
  return { status: teamSessionStatusLabel(rowSessionState(row), row.status), row };
}

function sessionValue(value: string | null | undefined, usesDefault: boolean | undefined) {
  if (value) return value;
  return usesDefault ? "Agent default" : "Unknown";
}

function environmentLabel(
  session: ProjectIdentity["active_session"],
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

const COLUMNS = ["Role", "Harness", "Model", "Environment", "Status"];
const GRID = "@min-[32rem]/overview:grid-cols-[minmax(0,1.2fr)_repeat(4,minmax(0,1fr))]";

export function FactoryTeamOverview({
  identities,
  rows,
  onEditTeam,
}: {
  identities: ProjectIdentity[];
  rows: ReadonlyMap<string, Conversation | null | undefined>;
  onEditTeam: (memberId: string) => void;
}) {
  const descriptionPrefix = useId();
  const { data: hosts, isPending: hostsPending } = useHosts({ includeSandbox: true });
  const hostsById = useMemo(
    () => new Map((hosts ?? []).map((host) => [host.host_id, host])),
    [hosts],
  );
  const roles = [
    ...teamMembers(identities).filter((identity) => !identity.retired),
    ...identities.filter((identity) => identity.retired),
  ];

  if (!roles.length) return <p className="text-sm text-muted-foreground">No team members.</p>;

  return (
    <div className="@container/overview">
      <div
        aria-hidden="true"
        className={`hidden gap-3 px-3 py-2 text-xs font-medium text-muted-foreground @min-[32rem]/overview:grid ${GRID}`}
      >
        {COLUMNS.map((column) => (
          <span key={column}>{column}</span>
        ))}
      </div>
      <ul aria-label="Team overview" className="flex flex-col gap-1">
        {roles.map((identity) => (
          <FactoryTeamOverviewRow
            key={identity.id}
            identity={identity}
            listed={identity.active_session_id ? rows.get(identity.active_session_id) : undefined}
            hostsById={hostsById}
            hostsPending={hostsPending}
            descriptionPrefix={descriptionPrefix}
            onEditTeam={onEditTeam}
          />
        ))}
      </ul>
    </div>
  );
}

function FactoryTeamOverviewRow({
  identity,
  listed,
  hostsById,
  hostsPending,
  descriptionPrefix,
  onEditTeam,
}: {
  identity: ProjectIdentity;
  listed: Conversation | null | undefined;
  hostsById: ReadonlyMap<string, Host>;
  hostsPending: boolean;
  descriptionPrefix: string;
  onEditTeam: (memberId: string) => void;
}) {
  const { status, row } = useTeamSessionStatus(
    identity.retired ? null : identity.active_session_id,
    listed,
  );
  const summary = identity.active_session;
  const session =
    summary && row?.host_id !== undefined ? { ...summary, host_id: row.host_id } : summary;
  const hasSession = !identity.retired && identity.active_session_id !== null;
  const values = [
    identity.name,
    hasSession
      ? sessionValue(
          session?.harness === "auto" ? null : session?.harness,
          session?.harness_uses_agent_default,
        )
      : "—",
    hasSession ? sessionValue(session?.model, session?.model_uses_agent_default) : "—",
    hasSession ? environmentLabel(session, hostsById, hostsPending) : "—",
    identity.retired ? "Retired" : !hasSession ? "No session" : status || "Unknown",
  ];
  const descriptionId = `${descriptionPrefix}-${identity.id}`;
  return (
    <li>
      <button
        type="button"
        aria-label={identity.name}
        aria-describedby={descriptionId}
        onClick={() => onEditTeam(identity.id)}
        className={`grid w-full cursor-pointer gap-2 rounded-md border p-3 text-left text-sm hover:bg-muted/50 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none @min-[32rem]/overview:gap-3 @min-[32rem]/overview:border-transparent ${GRID}`}
      >
        <span id={descriptionId} className="sr-only">
          {values
            .slice(1)
            .map((value, index) => `${COLUMNS[index + 1]}: ${value}`)
            .join(". ")}
        </span>
        {values.map((value, index) => (
          <span key={COLUMNS[index]} className="flex min-w-0 gap-3 @min-[32rem]/overview:block">
            <span className="w-24 shrink-0 text-muted-foreground @min-[32rem]/overview:hidden">
              {COLUMNS[index]}
            </span>
            {index === 4 && value === "Failed" ? (
              <Badge variant="destructive" className="shrink-0">
                {value}
              </Badge>
            ) : (
              <span className="min-w-0 break-words">{value}</span>
            )}
          </span>
        ))}
      </button>
    </li>
  );
}
