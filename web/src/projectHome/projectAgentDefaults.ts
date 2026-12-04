import type { Agent } from "@/hooks/useAgents";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import { harnessReadinessOnHost } from "@/lib/harnessSetup";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";

/** Catalog order and host readiness decide the default; an explicit pick stays explicit. */
export function firstAvailableNativeAgent(agents: readonly AvailableAgent[], host?: Host) {
  return agents.find((agent) => {
    const native = nativeCodingAgentForAvailableAgent(agent);
    return native && (!host || harnessReadinessOnHost(native.harness, host).selectable);
  });
}

/** Project identity follows the selected agent, not the main-session role. */
export function projectAgentDescription(
  agent: Pick<Agent, "name" | "description"> | undefined,
): string | null {
  return agent?.description?.trim() || null;
}
