// The pure rules behind a new automation's default policies; the dialog tests cover their wiring.
import { describe, expect, it } from "vitest";

import {
  EMPTY_POLICY_DRAFT,
  SLACK_POLICY_HANDLER,
  TOOL_ALLOWLIST_HANDLER,
  changedPolicyDraft,
  defaultAutomationPolicies,
  defaultSlackPolicyName,
  defaultsForSlackDirectMessages,
  draftPolicies,
  sameSlackChannels,
  unlistedServicesWarning,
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

describe("defaultsForSlackDirectMessages", () => {
  const defaults = defaultAutomationPolicies(REGISTRY);
  const opensDirectMessages = REGISTRY.map((candidate) =>
    candidate.handler === SLACK_POLICY_HANDLER
      ? {
          ...candidate,
          params_schema: { properties: { allow_direct_messages: { type: "boolean" } } },
        }
      : candidate,
  );

  it("has the Slack default read direct messages and no channel", () => {
    expect(defaultsForSlackDirectMessages(defaults, opensDirectMessages)).toEqual([
      { name: "session_containment", handler: "pkg.contain" },
      {
        name: "slack_watched_channels",
        handler: SLACK_POLICY_HANDLER,
        factoryParams: { read_channels: [], allow_direct_messages: true },
      },
    ]);
  });

  it("leaves the Slack default out on a server whose policy cannot open direct messages", () => {
    expect(defaultsForSlackDirectMessages(defaults, REGISTRY)).toEqual([
      { name: "session_containment", handler: "pkg.contain" },
    ]);
  });
});

describe("a new automation's policy draft", () => {
  const [containment, slack] = defaultAutomationPolicies(REGISTRY);
  const own = { name: "ask", handler: "pkg.ask" };

  it("keeps a removed default removed and an added policy added as the defaults change", () => {
    let draft = changedPolicyDraft([containment, slack], EMPTY_POLICY_DRAFT, [slack, own]);
    expect(draft).toEqual({ removedDefaults: ["session_containment"], added: [own] });
    expect(draftPolicies([containment, slack], draft)).toEqual([slack, own]);

    // The Slack default stops applying (a direct-message trigger), then applies again.
    expect(draftPolicies([containment], draft)).toEqual([own]);
    draft = changedPolicyDraft([containment], draft, []);
    expect(draft).toEqual({ removedDefaults: ["session_containment"], added: [] });
    expect(draftPolicies([containment, slack], draft)).toEqual([slack]);
  });
});

describe("unlistedServicesWarning", () => {
  const registry = [
    {
      ...entry(TOOL_ALLOWLIST_HANDLER, {
        name: "allowed_tools",
        factory_params: { groups: ["agent", "slack"] },
      }),
      name: "Allowed Tools",
    },
  ];
  const allowlist = {
    name: "allowed_tools",
    handler: TOOL_ALLOWLIST_HANDLER,
    factoryParams: { groups: ["agent", "slack"] },
  };
  const github = { id: "github", title: "GitHub" };
  const jira = { id: "jira", title: "Jira" };
  const slack = { id: "slack", title: "Slack" };

  it("names the picked services the kept default does not list, and how to allow them", () => {
    expect(unlistedServicesWarning([allowlist], registry, [github, slack])).toBe(
      "Selecting GitHub does not let sessions call its tools: allowed_tools allows only the " +
        "tools it lists. To allow them, remove allowed_tools and add Allowed Tools again with " +
        "those tools, such as mcp__<server>__*.",
    );
    expect(unlistedServicesWarning([allowlist], registry, [github, jira])).toContain(
      "Selecting GitHub, Jira does not let sessions call their tools",
    );
    // A Slack service under another ID is not the server the Slack group lists.
    const namespaced = { id: "system.ai.slack", title: "Slack" };
    expect(unlistedServicesWarning([allowlist], registry, [namespaced])).toContain("Slack");
    const withoutSlack = { ...allowlist, factoryParams: { groups: ["agent"] } };
    expect(unlistedServicesWarning([withoutSlack], registry, [slack])).toContain("Slack");
  });

  it("says nothing when no service is unlisted or the default is not kept", () => {
    expect(unlistedServicesWarning([allowlist], registry, [])).toBeNull();
    expect(unlistedServicesWarning([allowlist], registry, [slack])).toBeNull();
    expect(unlistedServicesWarning([], registry, [github])).toBeNull();
    // So is one re-added under the default's name with tools of the owner's choosing.
    const customized = {
      ...allowlist,
      factoryParams: { groups: ["agent"], tools: ["mcp__github__*"] },
    };
    expect(unlistedServicesWarning([customized], registry, [github])).toBeNull();
    // The owner's own allowlist, under its own name, is theirs to get right.
    const own = { ...allowlist, name: "my_tools" };
    expect(unlistedServicesWarning([own], registry, [github])).toBeNull();
    expect(unlistedServicesWarning([allowlist], [entry("pkg.ask")], [github])).toBeNull();
  });
});

describe("sameSlackChannels", () => {
  it.each([
    [["a", "b"], ["b", "a"], true],
    [["a", "b"], ["a", "b", "a"], true],
    [["Eng"], ["eng"], true],
    [["a"], ["a", "b"], false],
    [[], [], true],
    [null, null, true],
    [[], null, false],
  ])("%j and %j: %s", (first, second, same) => {
    expect(sameSlackChannels(first, second)).toBe(same);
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
