import { useCallback, useMemo, useSyncExternalStore } from "react";
import { hashKey, type Query, useQueryClient } from "@tanstack/react-query";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import type { Conversation } from "@/hooks/useConversations";
import { liveSessionDetail } from "@/hooks/useOpenSessionRow";
import { harnessDisplayName } from "@/lib/agentLabels";
import { agentRootName } from "@/lib/forkHarness";
import {
  nativeCodingAgentForAgentName,
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForSession,
} from "@/lib/nativeCodingAgents";
import { isLastingRefusal } from "@/lib/queryRetry";
import { findCachedListRow, LIST_ROW_QUERY_ROOTS } from "@/lib/sessionListCache";
import type { Session } from "@/lib/types";

/** Reads already loaded rows only; a hidden session never consults its cached harness. */
function useCachedFactorySession(sessionId: string | null) {
  const client = useQueryClient();
  const failedReads = useMemo(() => new WeakMap<Query, boolean>(), []);
  const readFailed = useCallback(
    (query: Query | undefined) => {
      if (!query) return false;
      const failed =
        failedReads.get(query) ??
        (query.state.status === "error" || !!query.state.fetchFailureReason);
      failedReads.set(query, failed);
      return failed;
    },
    [failedReads],
  );
  const subscribe = useCallback(
    (onChange: () => void) =>
      sessionId === null
        ? () => undefined
        : client.getQueryCache().subscribe((event) => {
            const [root, id] = event.query.queryKey;
            const listEvent =
              LIST_ROW_QUERY_ROOTS.some((listRoot) => listRoot === root) ||
              root === "pinned-conversations";
            if (
              (listEvent || (root === "session" && id === sessionId)) &&
              event.type === "updated"
            ) {
              if (event.action.type === "error" || event.action.type === "failed")
                failedReads.set(event.query, true);
              // Only a completed read, never a stream or optimistic write, restores access.
              if (event.action.type === "success" && !event.action.manual)
                failedReads.set(event.query, false);
            }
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
    [client, sessionId, failedReads],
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
      readFailed(client.getQueryCache().get(hashKey(["session", sessionId]))) ||
      session?.status === "error" ||
      session?.fetchFailureReason
    )
      return undefined;
    const cachedRow =
      detail ??
      session?.data ??
      findCachedListRow(
        client,
        sessionId,
        (query) => !readFailed(query) && query.state.status === "success",
      );
    if (cachedRow) return cachedRow;
    const pinned = client.getQueryState<{ conversations: Conversation[] }>([
      "pinned-conversations",
    ]);
    return !readFailed(client.getQueryCache().get(hashKey(["pinned-conversations"]))) &&
      pinned?.status === "success"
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
      <FactoryHarnessIcon agent={agent} className="size-3.5 shrink-0" />
      <span className="truncate">{label}</span>
    </span>
  );
}

export function FactoryHarnessIcon({
  agent,
  className,
}: {
  agent: { name: string; harness: string | null };
  className?: string;
}) {
  return (
    <ComposerAgentIcon
      agent={{
        name: nativeCodingAgentForAvailableAgent(agent)?.agentName ?? "",
        harness: agent.harness,
      }}
      className={className}
    />
  );
}

export function useCachedFactoryHarness(sessionId: string | null) {
  const session = useCachedFactorySession(sessionId);
  const agent = factorySessionHarness(session);
  const label = agent ? harnessDisplayName(agent.harness, agent.name) : null;
  return agent && label ? { agent, label } : null;
}

/** Agent settings keep custom names, even when their harness is a native product. */
export function FactoryAgentLabel({ name }: { name: string }) {
  const native = nativeCodingAgentForAgentName(agentRootName(name));
  return native ? (
    <FactoryHarnessLabel agent={{ name: native.agentName, harness: native.harness }} />
  ) : (
    <span>{name}</span>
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
  const harness = useCachedFactoryHarness(sessionId);
  if (!harness) return null;
  const { agent, label } = harness;
  if (label === hideIfName) return null;
  if (textOnly) return label;
  return (
    <span className="inline-flex min-w-0 items-center gap-1">
      <FactoryHarnessLabel agent={agent} />
      {/* A narrow card shortens the harness name before the word "working". */}
      {working && <span className="shrink-0">working</span>}
    </span>
  );
}
