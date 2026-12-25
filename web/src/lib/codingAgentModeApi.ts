// The caller's choice of where Claude Code and Codex run
// (`omnigent/server/routes/user_settings.py`).

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useServerInfo } from "./CapabilitiesContext";
import { authenticatedFetch } from "./identity";
import { sdkCodingAgentIdFor } from "./nativeCodingAgents";
import { apiErrorFromResponse } from "./sessionsApi";

const CODING_AGENT_MODE_PATH = "/v1/settings/coding-agent-mode";
const CODING_AGENT_MODE_QUERY_KEY = ["settings", "coding-agent-mode"];

export type CodingAgentMode = "terminal" | "sdk";

/** Read the caller's mode; null when the server doesn't offer the setting. */
export async function getCodingAgentMode(): Promise<CodingAgentMode | null> {
  const res = await authenticatedFetch(CODING_AGENT_MODE_PATH);
  if (res.status === 404) return null;
  if (!res.ok) throw await apiErrorFromResponse(res);
  return ((await res.json()) as { mode: CodingAgentMode }).mode;
}

export async function saveCodingAgentMode(mode: CodingAgentMode): Promise<CodingAgentMode> {
  const res = await authenticatedFetch(CODING_AGENT_MODE_PATH, {
    method: "PUT",
    retryRateLimited: true,
    replaces: "settings:coding-agent-mode",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return ((await res.json()) as { mode: CodingAgentMode }).mode;
}

export function useCodingAgentMode(enabled = true) {
  return useQuery({
    queryKey: CODING_AGENT_MODE_QUERY_KEY,
    queryFn: getCodingAgentMode,
    staleTime: 30_000,
    enabled,
  });
}

/** Resolves the SDK agent that replaces a built-in row at launch, once the caller's mode is known. */
export function useSdkCodingAgentId(): (
  agent: Parameters<typeof sdkCodingAgentIdFor>[0],
) => Promise<string | undefined> {
  const client = useQueryClient();
  const info = useServerInfo();
  const unsupported = info !== "loading" && info.coding_agent_mode !== true;
  useCodingAgentMode(info !== "loading" && !unsupported);
  return async (agent) => {
    const sdkAgentId = sdkCodingAgentIdFor(agent);
    if (unsupported || sdkAgentId === undefined) return undefined;
    const mode = await client
      .ensureQueryData({ queryKey: CODING_AGENT_MODE_QUERY_KEY, queryFn: getCodingAgentMode })
      .catch(() => {
        throw new Error("Couldn't load your coding agent setting. Try again.");
      });
    return mode === "sdk" ? sdkAgentId : undefined;
  };
}

export function useSaveCodingAgentMode() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: saveCodingAgentMode,
    onSuccess: (mode) => client.setQueryData(CODING_AGENT_MODE_QUERY_KEY, mode),
  });
}
