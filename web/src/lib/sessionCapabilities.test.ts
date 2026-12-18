// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  capabilityLabelsForHarness,
  COPILOT_CAPABILITIES,
  effortLevelsForFamily,
  HARNESS_CAPABILITY_LABELS,
  SANDBOX_SWITCH_HOST_UNSUPPORTED,
  sessionActionRestrictions,
  supportsEffortControl,
  isFactoryRoleSession,
} from "./sessionCapabilities";

it.each([
  [{ labels: { "omnigent.project_identity_id": "orchestrator" } }, true],
  [{ labels: { "omnigent.project_identity_id": "reviewer-role" } }, true],
  [{ labels: { "omnigent.project_identity_id": " " } }, false],
  [
    {
      labels: { "omnigent.wrapper": "codex-native-ui", "omnigent.created_by_session_id": "parent" },
    },
    false,
  ],
  [null, false],
])("identifies a fixed Factory role project from canonical metadata: %j", (session, expected) => {
  expect(isFactoryRoleSession(session)).toBe(expected);
});

describe("session action restrictions", () => {
  it("keeps host switching restricted for the managed snapshot without access to its host record", () => {
    expect(sessionActionRestrictions({ labels: { "omnigent.host_type": "managed" } })).toEqual({
      switchHostDisabledReason: SANDBOX_SWITCH_HOST_UNSUPPORTED,
    });
  });

  it.each(["arclet", "lakebox"])(
    "keeps host switching restricted for the %s provider when the session has no synthetic label",
    (provider) => {
      expect(sessionActionRestrictions({ labels: {} }, { sandbox_provider: provider })).toEqual({
        switchHostDisabledReason: SANDBOX_SWITCH_HOST_UNSUPPORTED,
      });
    },
  );

  it("keeps host switching restricted for other sandbox providers, including repository labels", () => {
    expect(
      sessionActionRestrictions(
        { labels: { "omnigent.sandbox.repo": "https://github.com/org/repo" } },
        { sandbox_provider: "modal" },
      ),
    ).toEqual({ switchHostDisabledReason: SANDBOX_SWITCH_HOST_UNSUPPORTED });
  });

  it("keeps ordinary hosts switchable", () => {
    expect(sessionActionRestrictions({ labels: {} }, { sandbox_provider: null })).toEqual({
      switchHostDisabledReason: undefined,
    });
  });
});

describe("capabilityLabelsForHarness and COPILOT_CAPABILITIES", () => {
  it("exposes Copilot effort ladder and capability labels", () => {
    expect(COPILOT_CAPABILITIES.effort).toBe("copilot");
    expect(COPILOT_CAPABILITIES.effortLevels).toEqual(["low", "medium", "high", "xhigh"]);
    expect(COPILOT_CAPABILITIES.flags.subagents).toBe(true);
    expect(capabilityLabelsForHarness(COPILOT_CAPABILITIES.flags)).toEqual([
      HARNESS_CAPABILITY_LABELS.streaming,
      HARNESS_CAPABILITY_LABELS.interrupt,
      HARNESS_CAPABILITY_LABELS.images,
      HARNESS_CAPABILITY_LABELS.steering,
      HARNESS_CAPABILITY_LABELS.live_queue,
      HARNESS_CAPABILITY_LABELS.compaction,
      HARNESS_CAPABILITY_LABELS.subagents,
      HARNESS_CAPABILITY_LABELS.workspace_file_mentions,
    ]);
  });

  it("returns an empty list for missing capabilities", () => {
    expect(capabilityLabelsForHarness(null)).toEqual([]);
    expect(capabilityLabelsForHarness(undefined)).toEqual([]);
  });
});

describe("effortLevelsForFamily", () => {
  it("mirrors the server ladders for each declared family", () => {
    expect(effortLevelsForFamily("anthropic")).toEqual(["low", "medium", "high", "xhigh", "max"]);
    expect(effortLevelsForFamily("openai")).toEqual([
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
    ]);
    expect(effortLevelsForFamily("gemini")).toEqual(["low", "medium", "high"]);
    expect(effortLevelsForFamily("copilot")).toEqual(["low", "medium", "high", "xhigh"]);
    expect(effortLevelsForFamily("pi")).toEqual([
      "none",
      "minimal",
      "low",
      "medium",
      "high",
      "xhigh",
      "max",
    ]);
  });

  it("offers no ladder for none, codex-native (per-model), unknown, or absent", () => {
    // codex-native's ladder comes from the model catalog, not a fixed family.
    for (const family of ["none", "codex-native", "made-up", null, undefined]) {
      expect(effortLevelsForFamily(family)).toEqual([]);
    }
  });
});

describe("supportsEffortControl with a declared effort family", () => {
  it("shows the dial for a top-level label-less SDK session whose family has a ladder", () => {
    // WHY: claude-sdk / codex carry no wrapper label; their effort reaches the
    // executor through the session's reasoning_effort, so the family is the gate.
    expect(supportsEffortControl({ labels: {}, harness: "claude-sdk" }, "anthropic")).toBe(true);
    expect(supportsEffortControl({ labels: {}, harness: "codex" }, "openai")).toBe(true);
    expect(supportsEffortControl({ labels: {}, harness: "copilot" }, "copilot")).toBe(true);
  });

  it("still fails closed without a family, or with one that has no ladder", () => {
    expect(supportsEffortControl({ labels: {}, harness: "claude-sdk" })).toBe(false);
    expect(supportsEffortControl({ labels: {}, harness: "claude-sdk" }, null)).toBe(false);
    expect(supportsEffortControl({ labels: {}, harness: "cursor-native" }, "none")).toBe(false);
  });

  it("never gives a sub-agent child a dial, even with a ladder", () => {
    expect(
      supportsEffortControl(
        { labels: {}, harness: "claude-sdk", parentSessionId: "parent" },
        "anthropic",
      ),
    ).toBe(false);
  });

  it("leaves the native wrapper-label gate exactly as before", () => {
    expect(supportsEffortControl({ labels: { "omnigent.wrapper": "claude-code-native-ui" } })).toBe(
      true,
    );
    expect(supportsEffortControl({ labels: { "omnigent.wrapper": "cursor-native-ui" } })).toBe(
      false,
    );
    // A labelled native row ignores the family entirely.
    expect(
      supportsEffortControl({ labels: { "omnigent.wrapper": "cursor-native-ui" } }, "anthropic"),
    ).toBe(false);
    expect(supportsEffortControl(null, "anthropic")).toBe(false);
  });
});
