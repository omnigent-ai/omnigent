// @vitest-environment node
import { describe, expect, it } from "vitest";

import { effortLevelsForConv } from "./composerCapabilities";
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
