import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { AvatarStack } from "@/components/PresenceAvatars";
import { TooltipProvider } from "@/components/ui/tooltip";
import { factoryKeys, type TicketAsk, type TicketCardStatus } from "@/lib/factoryApi";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { FactoryAvatar } from "./FactoryAvatar";
import { askAudience, waitingOnText } from "./factoryTicketDecision";
import { apiRoleId } from "./factoryTicketLabels";

const REFRESH_MS = 30_000;
const EXPIRE_MS = 60_000;
const STALL_MS = 30 * 60_000;
const CardStatusContext = createContext({
  enabled: false,
  viewerId: null as string | null,
});
const CardStatusClock = createContext(0);
export const useCardStatus = () => useContext(CardStatusContext);

/** One clock ages status and refreshes active board queries, excluding status-free search. */
export function CardStatusProvider({
  projectId,
  enabled,
  visible,
  children,
}: {
  projectId: string;
  enabled: boolean;
  visible: boolean;
  children: ReactNode;
}) {
  const client = useQueryClient();
  const [now, setNow] = useState(Date.now);
  // The shell resolves identity; subscribing here adds no identity request when beta is off.
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const refreshedAt = useRef(Date.now());
  useEffect(() => {
    if (!enabled) return;
    const tick = () => {
      if (!visible || document.visibilityState === "hidden") return;
      const current = Date.now();
      setNow(current);
      if (current - refreshedAt.current >= REFRESH_MS) {
        refreshedAt.current = current;
        void client.refetchQueries(
          {
            queryKey: factoryKeys.board(projectId),
            type: "active",
            predicate: (query) =>
              query.queryKey[factoryKeys.boardView(projectId, null, {}).length] !== "search",
          },
          { cancelRefetch: false },
        );
      }
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [client, projectId, enabled, visible]);
  const value = useMemo(() => ({ enabled, viewerId }), [enabled, viewerId]);
  return (
    <CardStatusContext.Provider value={value}>
      <CardStatusClock.Provider value={now}>{children}</CardStatusClock.Provider>
    </CardStatusContext.Provider>
  );
}

function elapsedSinceReceipt(status: TicketCardStatus, now: number): number {
  return Math.max(0, now - (status.receivedAt ?? now));
}

function waitText(
  wait: NonNullable<TicketCardStatus["wait"]>,
  serverNow: number,
  viewerId: string | null,
  ask: TicketAsk | null | undefined,
): string {
  if (wait.kind === "person") {
    const audience = askAudience(
      ask ?? { reason: "question", question: null, responders: wait.responders },
      viewerId,
    );
    return audience.kind === "none" ? "Waiting on a response" : waitingOnText(audience);
  }
  if (wait.kind === "sign_off") {
    if (wait.reason === "product-ok") return "Waiting on product approval";
    if (wait.reason === "risk-ok") return "Waiting on risk sign-off";
    if (wait.reason === "owner-ok") return "Waiting on owner sign-off";
  }
  if (wait.kind === "until" && wait.until !== null && Number.isFinite(wait.until)) {
    return wait.until * 1000 <= serverNow
      ? "Wait time reached"
      : `Waiting until ${new Date(wait.until * 1000).toLocaleString()}`;
  }
  return "Waiting";
}

/** Recorded list facts only; this hint grants no response or session access. */
export function TicketCardStatusLine({
  status,
  ask,
}: {
  status: TicketCardStatus | null | undefined;
  ask?: TicketAsk | null;
}) {
  const { enabled, viewerId } = useCardStatus();
  const now = useContext(CardStatusClock);
  if (!enabled || !status) return null;
  const agents = status.agents;
  const known = agents?.filter((agent) => agent.state !== "unknown") ?? [];
  const updates = known.flatMap((agent) => (agent.last_update !== null ? [agent.last_update] : []));
  const lastUpdate = updates.length ? Math.max(...updates) : null;
  const stale = now - (status.receivedAt ?? status.observed_at * 1000) >= EXPIRE_MS;
  const elapsed = elapsedSinceReceipt(status, now);
  const updateAge =
    lastUpdate === null ? null : Math.max(0, (status.observed_at - lastUpdate) * 1000) + elapsed;
  const running = known.some((agent) => agent.state === "running");
  let text: string | null = null;
  if (status.wait) text = waitText(status.wait, status.observed_at * 1000 + elapsed, viewerId, ask);
  else if (running) {
    if (stale) text = "Session activity unknown";
    else if (updateAge !== null && updateAge >= STALL_MS) {
      const minutes = Math.floor(updateAge / 60_000);
      text = `Possibly stalled · no recorded session update for ${minutes} min`;
    } else text = "Linked session running";
  } else if (
    agents === null ||
    agents.some((agent) => !["idle", "archived"].includes(agent.state))
  ) {
    text = "Session activity unknown";
  }
  const total = status.agents_total;
  const capped = status.agents_total_capped === true;
  const count =
    total !== null && total > 0
      ? `${total}${capped ? "+" : ""} ${total === 1 ? "agent" : "agents"}`
      : null;
  const named = (agents ?? []).flatMap((agent) =>
    agent.name !== null ? [{ ...agent, name: agent.name }] : [],
  );
  if (!text && !count) return null;
  return (
    <span
      data-testid="factory-card-status"
      className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground"
    >
      {text && (
        <span
          data-testid="factory-card-status-text"
          className="min-w-0 flex-1 truncate"
          title={text}
        >
          {text}
        </span>
      )}
      {count &&
        (named.length > 0 && total !== null ? (
          <TicketAgentChips agents={named} total={total} capped={capped} />
        ) : (
          <span className="shrink-0 tabular-nums">{count}</span>
        ))}
      <span className="sr-only">
        {named.length > 0 && count && `${count}. `}
        {agents?.map((agent) => {
          if (agent.state === "unknown") return "Session activity unknown. ";
          const state =
            stale && agent.state === "running" ? "Session activity unknown" : agent.state;
          return `${agent.name ?? "Linked session"}: ${state}. ${agent.last_update !== null ? `Last recorded session update: ${new Date(agent.last_update * 1000).toLocaleString()}. ` : ""}`;
        })}
      </span>
    </span>
  );
}

type NamedCardAgent = NonNullable<TicketCardStatus["agents"]>[number] & { name: string };

/** The ticket's linked agents as overlapping avatars, named in tooltips, with the rest as `+N`. */
function TicketAgentChips({
  agents,
  total,
  capped,
}: {
  agents: NamedCardAgent[];
  total: number;
  capped: boolean;
}) {
  const more = Math.max(0, total - agents.length);
  return (
    // Text-only tooltips close on leave, so the neighboring chip's opens at once.
    <TooltipProvider delayDuration={0} disableHoverableContent>
      {/* The status line's screen reader text already names each agent and the count. */}
      <AvatarStack
        overlap
        aria-hidden
        data-testid="factory-card-agents"
        overflowTestId="factory-card-agents-more"
        className="ml-auto"
        countClassName="size-5 text-[0.5625rem] font-semibold tabular-nums"
        items={agents.map((agent) => ({
          id: agent.session_id,
          name: agent.name,
          tooltip: agent.name,
          avatar: (
            <FactoryAvatar
              small
              name={agent.name}
              colorKey={agent.identity_id ? apiRoleId(agent.identity_id) : undefined}
            />
          ),
        }))}
        more={more}
        moreLabel={`${more}${capped ? "+" : ""} more ${more === 1 && !capped ? "agent" : "agents"}`}
      />
    </TooltipProvider>
  );
}
