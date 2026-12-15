import { useSyncExternalStore } from "react";
import { useSessionAgent } from "@/hooks/useAgents";
import { useHostFileMentions } from "@/hooks/useHosts";
import { useFileMentionHarnesses } from "@/lib/agentLabels";
import { harnessSupportsFileMentions, resolveMentionHarness } from "@/lib/composerMentions";
import { getSessionHost, subscribeSessionHostChanges } from "@/lib/sessionHost";

export function useSessionFileMentions(
  sessionId: string | null,
  harness: string | null | undefined,
  hostId: string | null | undefined,
  enabled = true,
): boolean {
  const { data: agent } = useSessionAgent(enabled && harness === "acp" ? sessionId : null);
  const target = resolveMentionHarness(harness, agent?.harness);
  const inheritedHost = useSyncExternalStore(subscribeSessionHostChanges, () =>
    sessionId && !hostId && target?.startsWith("acp:") ? getSessionHost(sessionId) : null,
  );
  const advertised = useHostFileMentions(
    enabled && target?.startsWith("acp:") ? (hostId ?? inheritedHost) : null,
  );
  const declared = useFileMentionHarnesses(enabled);
  return enabled && harnessSupportsFileMentions(target, declared, advertised);
}
