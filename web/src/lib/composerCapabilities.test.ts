// @vitest-environment node
import { describe, expect, it } from "vitest";

import { effortLevelsForConv, sdkEffortFamilyForHarness } from "./composerCapabilities";
import type { NativeModelOption } from "./types";

const levels = (...efforts: string[]) => efforts.map((reasoningEffort) => ({ reasoningEffort }));

const ACP_OPTIONS: NativeModelOption[] = [
  { id: "fast", isDefault: true, supportedReasoningEfforts: levels("low", "high") },
  { id: "deep", supportedReasoningEfforts: levels("medium", "high", "xhigh") },
];

describe("effortLevelsForConv for an ACP agent", () => {
  const conv = { labels: {}, harness: "acp" };

  it("offers the levels the agent reported for the model the session is on", () => {
    expect(effortLevelsForConv(conv, ACP_OPTIONS, "deep", "acp")).toEqual([
      "medium",
      "high",
      "xhigh",
    ]);
  });

  it("falls back to the default row while the live model is unknown", () => {
    expect(effortLevelsForConv(conv, ACP_OPTIONS, null, "acp")).toEqual(["low", "high"]);
    expect(effortLevelsForConv(conv, ACP_OPTIONS, "unlisted", "acp")).toEqual(["low", "high"]);
  });

  it("offers nothing until the agent has reported its levels", () => {
    expect(effortLevelsForConv(conv, [], "deep", "acp")).toEqual([]);
    expect(effortLevelsForConv(conv, [{ id: "fast", isDefault: true }], null, "acp")).toEqual([]);
  });
});

describe("sdkEffortFamilyForHarness for an ACP agent", () => {
  // A server without ACP agents of its own lists only the builtin ACP rows.
  const catalog = { grok: "acp", "claude-sdk": "anthropic" };

  it.each(["acp", "acp:antigravity", "grok"])("resolves %s to the acp family", (harness) => {
    expect(sdkEffortFamilyForHarness(harness, catalog)).toBe("acp");
  });

  it("leaves other harnesses to the catalog", () => {
    expect(sdkEffortFamilyForHarness("claude-sdk", catalog)).toBe("anthropic");
    expect(sdkEffortFamilyForHarness("unlisted", catalog)).toBeNull();
  });
});
