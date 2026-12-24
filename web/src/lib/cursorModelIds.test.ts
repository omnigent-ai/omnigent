// Guards the web copy of Cursor's base-id rule against drifting from the host's parser.
import { describe, expect, it } from "vitest";

import { cursorBaseModelId } from "./cursorModelIds";

describe("cursorBaseModelId", () => {
  it.each([
    ["gpt-5.3-codex-high-fast", "gpt-5.3-codex"],
    ["claude-4.6-sonnet-thinking", "claude-sonnet-4-6"],
    ["grok-4.7", "grok-4.7"],
  ])("maps %s to %s", (variant, base) => {
    expect(cursorBaseModelId(variant)).toBe(base);
  });
});
