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

/** A new automation's policies: the defaults its owner kept, then the ones they added. */
export interface PolicyDraft {
  /** Names of defaults the owner removed; a default that stops applying is not in here. */
  removedDefaults: string[];
  added: ScheduledTaskPolicy[];
}

export const EMPTY_POLICY_DRAFT: PolicyDraft = { removedDefaults: [], added: [] };

/** The list a draft shows and saves, given the defaults that apply right now. */
export function draftPolicies(
  defaults: ScheduledTaskPolicy[],
  draft: PolicyDraft,
): ScheduledTaskPolicy[] {
  return [
    ...defaults.filter((policy) => !draft.removedDefaults.includes(policy.name)),
    ...draft.added,
  ];
}

/**
 * The draft after its row changed to `next`. Only a default the row showed and `next`
 * dropped counts as removed, so one that applies later still appears.
 */
export function changedPolicyDraft(
  defaults: ScheduledTaskPolicy[],
  draft: PolicyDraft,
  next: ScheduledTaskPolicy[],
): PolicyDraft {
  const shownDefaults = draftPolicies(defaults, { ...draft, added: [] });
  const kept = new Set(next.map((policy) => policy.name));
  const shown = new Set(shownDefaults.map((policy) => policy.name));
  const droppedNow = [...shown].filter((name) => !kept.has(name));
  return {
    removedDefaults: [...new Set([...draft.removedDefaults, ...droppedNow])],
    added: next.filter((policy) => !shown.has(policy.name)),
  };
}

/** Whether two lists name the same Slack channels, whatever their order or repeats. */
export function sameSlackChannels(first: string[] | null, second: string[] | null): boolean {
  if (first === null || second === null) return first === second;
  const canonical = (channels: string[]) =>
    [...new Set(channels.map((channel) => channel.toLowerCase()))].sort().join("\n");
  return canonical(first) === canonical(second);
}
