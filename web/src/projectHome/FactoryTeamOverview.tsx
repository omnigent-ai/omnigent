import { useId, useMemo } from "react";
import { Badge } from "@/components/ui/badge";
import { useHosts, type Host } from "@/hooks/useHosts";
import { getSessionState, type SessionState } from "@/hooks/useSessionState";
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

function rosterStatus(session: NonNullable<ProjectIdentity["active_session"]>) {
  const waiting = session.state === "waiting for approval";
  const state = getSessionState(
    {
      status: session.state === "running" || waiting ? "running" : "idle",
      pending_elicitations_count: waiting
        ? Math.max(1, session.pending_elicitations_count)
        : session.pending_elicitations_count,
      blocked_on: session.blocked_on,
    },
    session.state === "error" || session.state === "disconnected" ? session.state : null,
  );
  return teamSessionStatusLabel(state, session.state);
}

function roleStatusLabel(identity: ProjectIdentity, hasSession: boolean) {
  if (identity.retired) return "Retired";
  if (!hasSession) return "No session";
  return identity.active_session ? rosterStatus(identity.active_session) : "Unknown";
}

function sessionValue(value: string | null | undefined, usesDefault: boolean | undefined) {
  if (value) return value;
  return usesDefault ? "Agent default" : "Unknown";
}

function environmentLabel(
  session: ProjectIdentity["active_session"],
  hostsById: ReadonlyMap<string, Host>,
  hostsLoaded: boolean,
) {
  if (!session) return "Unknown";
  if (session.sandbox_status) return `Sandbox (${session.sandbox_status})`;
  if (session.host_id === undefined) return "Unknown";
  if (session.host_id && !hostsById.has(session.host_id)) {
    if (!hostsLoaded) return sessionLocationLabel(session, hostsById);
    return session.is_sandbox ? "Sandbox" : "Remote host";
  }
  if (session.is_sandbox && !session.host_id) return "Sandbox";
  return sessionLocationLabel(session, hostsById);
}

const COLUMNS = ["Role", "Harness", "Model", "Environment", "Status"];
const GRID = "@min-[32rem]/overview:grid-cols-[minmax(0,1.2fr)_repeat(4,minmax(0,1fr))]";

export function FactoryTeamOverview({
  identities,
  onEditTeam,
}: {
  identities: ProjectIdentity[];
  onEditTeam: (memberId: string) => void;
}) {
  const descriptionPrefix = useId();
  const { data: hosts, isSuccess: hostsLoaded } = useHosts({ includeSandbox: true });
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
        {roles.map((identity) => {
          const session = identity.active_session;
          const hasSession = !identity.retired && identity.active_session_id !== null;
          const values = [
            identity.name,
            hasSession ? sessionValue(session?.harness, session?.harness_uses_agent_default) : "—",
            hasSession ? sessionValue(session?.model, session?.model_uses_agent_default) : "—",
            hasSession ? environmentLabel(session, hostsById, hostsLoaded) : "—",
            roleStatusLabel(identity, hasSession),
          ];
          const descriptionId = `${descriptionPrefix}-${identity.id}`;
          return (
            <li key={identity.id}>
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
                  <span
                    key={COLUMNS[index]}
                    className="flex min-w-0 gap-3 @min-[32rem]/overview:block"
                  >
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
        })}
      </ul>
    </div>
  );
}
