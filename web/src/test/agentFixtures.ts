import type { QueryClient } from "@tanstack/react-query";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { HarnessCatalog } from "@/lib/agentLabels";

/** A fresh available-agent record; identity and scenario-specific fields stay at the call site. */
export function testAgent(
  id: string,
  name: string,
  overrides: Partial<Omit<AvailableAgent, "id" | "name">> = {},
): AvailableAgent {
  return {
    id,
    name,
    display_name: name,
    description: null,
    harness: null,
    skills: [],
    ...overrides,
  };
}

/** Seeds the harness catalog `/v1/harnesses` returns, with `harnesses` taking file mentions. */
export function seedFileMentionHarnesses(client: QueryClient, harnesses: readonly string[]): void {
  client.setQueryData<HarnessCatalog>(["harness-labels"], {
    labels: {},
    setupSteps: {},
    acpHarnesses: new Set(),
    effortFamilies: {},
    fileMentionHarnesses: new Set(harnesses),
    workspaceTrustPreAnsweredHarnesses: new Set(),
    factoryRoleModes: {},
  });
}
