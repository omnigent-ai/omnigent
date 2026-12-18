import type { PolicyRegistryEntry } from "@/hooks/usePolicies";
import type { ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";

/** The registry handler whose default limits Slack reads to an automation's channels. */
export const SLACK_POLICY_HANDLER = "omnigent.policies.builtins.slack.slack_policy";

/** The registry handler whose default limits an automation's sessions to listed tools. */
export const TOOL_ALLOWLIST_HANDLER = "omnigent.policies.builtins.tool_allowlist.allow_only_tools";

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

/** `policies` with `params` set on the default Slack policy; `policies` itself when it holds none. */
function withDefaultSlackParams(
  policies: ScheduledTaskPolicy[],
  slackPolicyName: string | null,
  params: Record<string, unknown>,
): ScheduledTaskPolicy[] {
  const watches = (policy: ScheduledTaskPolicy) =>
    policy.handler === SLACK_POLICY_HANDLER && policy.name === slackPolicyName;
  if (!policies.some(watches)) return policies;
  return policies.map((policy) =>
    watches(policy) ? { ...policy, factoryParams: { ...policy.factoryParams, ...params } } : policy,
  );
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
  return withDefaultSlackParams(policies, slackPolicyName, { read_channels: channels });
}

/** Whether the server's Slack policy can open direct messages; an older server's cannot. */
export function slackPolicyReadsDirectMessages(registry: PolicyRegistryEntry[]): boolean {
  const entry = registry.find((candidate) => candidate.handler === SLACK_POLICY_HANDLER);
  const properties = entry?.params_schema?.properties;
  return (
    typeof properties === "object" && properties !== null && "allow_direct_messages" in properties
  );
}

/**
 * The defaults for a trigger that watches direct messages: the default Slack policy reads
 * the owner's direct messages and no channel. On a server whose Slack policy cannot open
 * direct messages, the Slack default is left out instead, since it would block the trigger.
 */
export function defaultsForSlackDirectMessages(
  defaults: ScheduledTaskPolicy[],
  registry: PolicyRegistryEntry[],
): ScheduledTaskPolicy[] {
  const slackPolicyName = defaultSlackPolicyName(registry);
  if (!slackPolicyReadsDirectMessages(registry)) {
    return defaults.filter(
      (policy) => !(policy.handler === SLACK_POLICY_HANDLER && policy.name === slackPolicyName),
    );
  }
  return withDefaultSlackParams(defaults, slackPolicyName, {
    read_channels: [],
    allow_direct_messages: true,
  });
}

/**
 * A warning that the default tool allowlist does not let sessions call the tools of
 * the MCP services picked for them, or null when it is not kept or covers them all.
 * The allowlist is never widened for the owner: they replace it to allow a service.
 */
export function unlistedServicesWarning(
  policies: ScheduledTaskPolicy[],
  registry: PolicyRegistryEntry[],
  services: { id: string; title: string }[],
): string | null {
  const entry = registry.find((candidate) => candidate.handler === TOOL_ALLOWLIST_HANDLER);
  const allowlist = entry?.automation_default;
  if (!entry || !allowlist) return null;
  const kept = policies.find(
    (policy) => policy.handler === TOOL_ALLOWLIST_HANDLER && policy.name === allowlist.name,
  );
  if (!kept) return null;
  // Names the owner listed may cover a service's tools; only the groups are known here.
  const tools = kept.factoryParams?.tools;
  if (Array.isArray(tools) && tools.length > 0) return null;
  // The Slack group lists the tools of a server named "slack" and of no other service.
  const groups = kept.factoryParams?.groups;
  const listsSlack = Array.isArray(groups) && groups.includes("slack");
  const unlisted = services.filter((service) => !(listsSlack && service.id === "slack"));
  if (unlisted.length === 0) return null;
  const titles = unlisted.map((service) => service.title).join(", ");
  return (
    `Selecting ${titles} does not let sessions call ${unlisted.length === 1 ? "its" : "their"} ` +
    `tools: ${allowlist.name} allows only the tools it lists. To allow them, remove ` +
    `${allowlist.name} and add ${entry.name} again with those tools, such as mcp__<server>__*.`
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
