import type { QueryClient } from "@tanstack/react-query";
import { fetchPickerAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import {
  agentHasAdvancedSettings,
  partitionPickerEntries,
  selectableSessionAgents,
} from "@/lib/agentGrouping";
import { HARNESS_CATALOG_QUERY } from "@/lib/agentLabels";
import {
  pickerCuration,
  sandboxOptionLabel,
  sandboxProviderOptions,
  type ServerInfo,
} from "@/lib/capabilities";
import type { ExtensionAgentsResponse, ExtensionSandboxProvider } from "../types";
import { ExtensionHostServiceError } from "./errors";

function loadedInfo(info: ServerInfo | "loading"): ServerInfo {
  if (info === "loading") {
    throw new ExtensionHostServiceError("Unavailable", "Server info has not loaded");
  }
  return info;
}

/**
 * The deployment-curated agents available to start a new session, plus the
 * shared Agent Harness catalog once (reconstructed per agent in the SDK so
 * large catalogs stay within the RPC response budget).
 */
export async function listNewSessionAgents(
  queryClient: QueryClient,
  info: ServerInfo | "loading",
  sessionAgents: AvailableAgent[],
): Promise<ExtensionAgentsResponse> {
  const loaded = loadedInfo(info);
  const harnessCatalog = await queryClient.fetchQuery(HARNESS_CATALOG_QUERY);
  const agents = selectableSessionAgents(
    await fetchPickerAgents(
      queryClient,
      loaded.agent_install === true,
      harnessCatalog,
      sessionAgents,
    ),
    pickerCuration(loaded).restrictToAgentNames,
  );
  const harnessRows = new Set(partitionPickerEntries(agents).harnesses);
  const harnesses = Object.entries(harnessCatalog.labels).map(([id, label]) => ({ id, label }));
  return {
    harnesses,
    agents: agents.map((agent) => ({
      name: agent.name,
      label: agent.display_name,
      kind: harnessRows.has(agent) ? "harness" : "agent",
      harness: agent.harness ?? null,
      supportsHarnessChoice: agentHasAdvancedSettings(agent, harnessCatalog.labels),
    })),
  };
}

/** The managed sandbox providers the composer's host menu offers, with its labels. */
export function listSandboxProviders(info: ServerInfo | "loading"): ExtensionSandboxProvider[] {
  const loaded = loadedInfo(info);
  if (!loaded.managed_sandboxes_enabled) return [];
  return sandboxProviderOptions(loaded)
    .filter((id): id is string => id !== null)
    .map((id) => ({ id, label: sandboxOptionLabel(id) }));
}
