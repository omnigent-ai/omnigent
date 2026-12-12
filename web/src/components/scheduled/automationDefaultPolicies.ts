import type { PolicyRegistryEntry } from "@/hooks/usePolicies";
import type { ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";

/** The registry handler whose default limits Slack reads to an automation's channels. */
export const SLACK_POLICY_HANDLER = "omnigent.policies.builtins.slack.slack_policy";

/** The policies a new automation starts with: the registry entries that declare a default. */
export function defaultAutomationPolicies(registry: PolicyRegistryEntry[]): ScheduledTaskPolicy[] {
  return registry.flatMap((entry) => {
    const declared = entry.automation_default;
    if (!declared) return [];
    return [
      {
        name: declared.name,
        handler: entry.handler,
        ...(declared.factory_params ? { factoryParams: declared.factory_params } : {}),
      },
    ];
  });
}

/** The name the registry gives the default Slack policy, if it declares one. */
export function defaultSlackPolicyName(registry: PolicyRegistryEntry[]): string | null {
  const entry = registry.find((candidate) => candidate.handler === SLACK_POLICY_HANDLER);
  return entry?.automation_default?.name ?? null;
}

/**
 * `policies` with the default Slack policy reading `channels`, the ones the automation's
 * trigger watches. Returns `policies` itself when it holds no such policy.
 */
export function withWatchedSlackChannels(
  policies: ScheduledTaskPolicy[],
  slackPolicyName: string | null,
  channels: string[],
): ScheduledTaskPolicy[] {
  const watches = (policy: ScheduledTaskPolicy) =>
    policy.handler === SLACK_POLICY_HANDLER && policy.name === slackPolicyName;
  if (!policies.some(watches)) return policies;
  return policies.map((policy) =>
    watches(policy)
      ? { ...policy, factoryParams: { ...policy.factoryParams, read_channels: channels } }
      : policy,
  );
}
