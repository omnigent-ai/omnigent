import { useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import type { Conversation } from "@/hooks/useConversations";
import { harnessDisplayName } from "@/lib/agentLabels";
import {
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForSession,
} from "@/lib/nativeCodingAgents";
import { isLastingRefusal } from "@/lib/queryRetry";
import { findCachedListRow } from "@/lib/sessionListCache";
import type { Session } from "@/lib/types";

/** Reads already loaded rows only; a hidden session never consults its cached harness. */
function useCachedFactorySession(sessionId: string | null) {
  const client = useQueryClient();
  return useSyncExternalStore(
    (changed) => (sessionId ? client.getQueryCache().subscribe(changed) : () => {}),
    () => {
      if (!sessionId) return undefined;
      const detail = client.getQueryState<Conversation | null>([
        "conversation-backfill",
        sessionId,
      ]);
      const session = client.getQueryState<Session | null>(["session", sessionId]);
      if (
        detail?.data === null ||
        session?.data === null ||
        [detail?.error, session?.error].some(
          (error) =>
            isLastingRefusal(error) || (error instanceof Error && /^40[134]\b/.test(error.message)),
        )
      )
        return undefined;
      return (
        detail?.data ??
        session?.data ??
        findCachedListRow(client, sessionId) ??
        client
          .getQueryData<{ conversations: Conversation[] }>(["pinned-conversations"])
          ?.conversations.find((row) => row.id === sessionId)
      );
    },
  );
}

export function factorySessionHarness(session: Session | Conversation | null | undefined) {
  if (!session) return null;
  const native = nativeCodingAgentForSession(session);
  const name =
    native?.agentName ?? ("agentName" in session ? session.agentName : session.agent_name) ?? "";
  const harness = native?.harness ?? session.harness ?? null;
  return harness || name ? { name, harness } : null;
}

export function FactoryHarnessLabel({
  agent,
}: {
  agent: { name: string; harness: string | null } | null;
}) {
  if (!agent) return null;
  const label = harnessDisplayName(agent.harness, agent.name);
  if (!label) return null;
  return (
    <span className="inline-flex min-w-0 items-center gap-1" title={label}>
      <ComposerAgentIcon
        agent={{
          name: nativeCodingAgentForAvailableAgent(agent)?.agentName ?? "",
          harness: agent.harness,
        }}
        className="size-3.5"
      />
      <span className="truncate">{label}</span>
    </span>
  );
}

export function FactoryCachedHarnessLabel({
  sessionId,
  working = false,
}: {
  sessionId: string | null;
  working?: boolean;
}) {
  const session = useCachedFactorySession(sessionId);
  const agent = factorySessionHarness(session);
  if (!agent) return null;
  return (
    <span className="inline-flex min-w-0 items-center gap-1">
      <FactoryHarnessLabel agent={agent} />
      {working && <span>working</span>}
    </span>
  );
}
