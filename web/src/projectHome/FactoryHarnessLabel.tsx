import { useCallback, useMemo, useSyncExternalStore } from "react";
import { hashKey, useQueryClient } from "@tanstack/react-query";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import type { Conversation } from "@/hooks/useConversations";
import { liveSessionDetail } from "@/hooks/useOpenSessionRow";
import { harnessDisplayName } from "@/lib/agentLabels";
import {
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForSession,
} from "@/lib/nativeCodingAgents";
import { isLastingRefusal } from "@/lib/queryRetry";
import { findCachedListRow, LIST_ROW_QUERY_ROOTS } from "@/lib/sessionListCache";
import type { Session } from "@/lib/types";

/** Reads already loaded rows only; a hidden session never consults its cached harness. */
function useCachedFactorySession(sessionId: string | null) {
  const client = useQueryClient();
  const sessionRead = useMemo(() => {
    const state = client.getQueryState(["session", sessionId]);
    return { failed: state?.status === "error" || !!state?.fetchFailureReason };
  }, [client, sessionId]);
  const subscribe = useCallback(
    (onChange: () => void) =>
      sessionId === null
        ? () => undefined
        : client.getQueryCache().subscribe((event) => {
            const [root, id] = event.query.queryKey;
            if (root === "session" && id === sessionId) {
              if (event.type === "removed") sessionRead.failed = false;
              if (event.type === "updated") {
                if (event.action.type === "error" || event.action.type === "failed")
                  sessionRead.failed = true;
                // Only a completed read, never an optimistic write, restores access.
                if (event.action.type === "success" && !event.action.manual)
                  sessionRead.failed = false;
              }
            }
            const listEvent =
              LIST_ROW_QUERY_ROOTS.some((listRoot) => listRoot === root) ||
              root === "pinned-conversations";
            // List changes cannot affect a label supplied by a direct row.
            if (
              listEvent &&
              (client.getQueryData(["conversation-backfill", sessionId]) ||
                client.getQueryData(["session", sessionId]))
            )
              return;
            if (
              listEvent ||
              ((root === "conversation-backfill" || root === "session") && id === sessionId)
            )
              onChange();
          }),
    [client, sessionId, sessionRead],
  );
  return useSyncExternalStore(subscribe, () => {
    if (!sessionId) return undefined;
    const detailQuery = client.getQueryCache().get(hashKey(["conversation-backfill", sessionId]));
    const detail = detailQuery?.state.data as Conversation | null | undefined;
    const session = client.getQueryState<Session | null>(["session", sessionId]);
    if (
      (detailQuery && liveSessionDetail(detailQuery, undefined) === null) ||
      detail === null ||
      session?.data === null ||
      isLastingRefusal(detailQuery?.state.error) ||
      // Optimistic writes and transient failures cannot establish read access.
      session?.status === "error" ||
      session?.fetchFailureReason ||
      sessionRead.failed
    )
      return undefined;
    const cachedRow =
      detail ??
      session?.data ??
      findCachedListRow(client, sessionId, (query) => query.state.status === "success");
    if (cachedRow) return cachedRow;
    const pinned = client.getQueryState<{ conversations: Conversation[] }>([
      "pinned-conversations",
    ]);
    return pinned?.status === "success"
      ? pinned.data?.conversations.find((row) => row.id === sessionId)
      : undefined;
  });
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
  hideIfName,
  textOnly = false,
}: {
  sessionId: string | null;
  working?: boolean;
  hideIfName?: string;
  textOnly?: boolean;
}) {
  const session = useCachedFactorySession(sessionId);
  const agent = factorySessionHarness(session);
  if (!agent) return null;
  const label = harnessDisplayName(agent.harness, agent.name);
  if (label === hideIfName) return null;
  if (textOnly) return label;
  return (
    <span className="inline-flex min-w-0 items-center gap-1">
      <FactoryHarnessLabel agent={agent} />
      {working && <span>working</span>}
    </span>
  );
}
