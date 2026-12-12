import { describe, expect, it } from "vitest";

import {
  SLACK_POLICY_HANDLER,
  defaultAutomationPolicies,
  defaultSlackPolicyName,
  withWatchedSlackChannels,
} from "./automationDefaultPolicies";
import { emptyTriggerFields, slackTriggerChannels } from "./triggerTemplates";
import type { PolicyRegistryEntry } from "@/hooks/usePolicies";

const entry = (
  handler: string,
  automation_default?: PolicyRegistryEntry["automation_default"],
): PolicyRegistryEntry => ({
  handler,
  kind: "factory",
  name: handler,
  description: "",
  params_schema: null,
  automation_default,
});

const REGISTRY = [
  entry("pkg.ask"),
  entry("pkg.contain", { name: "session_containment" }),
  entry(SLACK_POLICY_HANDLER, {
    name: "slack_watched_channels",
    factory_params: { read_channels: [] },
  }),
  // A server from before defaults sends null or nothing.
  entry("pkg.legacy", null),
];

describe("defaultAutomationPolicies", () => {
  it("lists the registry entries that declare a default, in registry order", () => {
    expect(defaultAutomationPolicies(REGISTRY)).toEqual([
      { name: "session_containment", handler: "pkg.contain" },
      {
        name: "slack_watched_channels",
        handler: SLACK_POLICY_HANDLER,
        factoryParams: { read_channels: [] },
      },
    ]);
    expect(defaultAutomationPolicies([entry("pkg.ask")])).toEqual([]);
    expect(defaultSlackPolicyName(REGISTRY)).toBe("slack_watched_channels");
    expect(defaultSlackPolicyName([entry(SLACK_POLICY_HANDLER)])).toBeNull();
  });
});

describe("withWatchedSlackChannels", () => {
  const policies = defaultAutomationPolicies(REGISTRY);

  it("sets the channels on the default Slack policy and keeps its other arguments", () => {
    const custom = [{ ...policies[1], factoryParams: { read_channels: [], allow_post: false } }];
    expect(
      withWatchedSlackChannels(custom, "slack_watched_channels", ["eng", "C0123ABCD"]),
    ).toEqual([
      {
        name: "slack_watched_channels",
        handler: SLACK_POLICY_HANDLER,
        factoryParams: { read_channels: ["eng", "C0123ABCD"], allow_post: false },
      },
    ]);
  });

  it("returns the same list when the default Slack policy is not in it", () => {
    const own = [{ name: "my_slack", handler: SLACK_POLICY_HANDLER }];
    expect(withWatchedSlackChannels(own, "slack_watched_channels", ["eng"])).toBe(own);
    expect(withWatchedSlackChannels(policies, null, ["eng"])).toBe(policies);
    expect(withWatchedSlackChannels([], "slack_watched_channels", ["eng"])).toEqual([]);
  });
});

describe("slackTriggerChannels", () => {
  const slack = { ...emptyTriggerFields("slack"), source: "slack" as const };

  it("gives a channel trigger's names and IDs without their prefix", () => {
    expect(slackTriggerChannels({ ...slack, scope: "#eng-support, C0123ABCD, " })).toEqual([
      "eng-support",
      "C0123ABCD",
    ]);
    expect(slackTriggerChannels({ ...slack, scope: "" })).toEqual([]);
  });

  it.each(["dm", "group_dm"])("gives none for a %s trigger, which watches people", (event) => {
    expect(slackTriggerChannels({ ...slack, event, scope: "alice" })).toBeNull();
  });

  it("gives none for another source", () => {
    expect(
      slackTriggerChannels({ ...emptyTriggerFields("jira"), source: "jira", scope: "ES" }),
    ).toBeNull();
  });
});
