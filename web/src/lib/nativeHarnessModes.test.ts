// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  APPROVAL_SKIPPING_PERMISSION_MODES,
  AUTOMATIC_REVIEW_MODE_BY_HARNESS,
  automaticApprovalSeedMode,
  canonicalNativeHarness,
  harnessAccountKey,
  nativeDefaultPermissionMode,
  nativePermissionOptions,
  permissionModeConcept,
} from "./nativeHarnessModes";

describe("nativePermissionOptions", () => {
  it.each([
    [
      "claude-native",
      ["default", "auto", "acceptEdits", "plan", "dontAsk", "bypassPermissions"],
      "default",
    ],
    [
      "codex-native",
      ["default", "ask-for-approval", "approve-for-me", "full-access", "read-only", "bypass"],
      "default",
    ],
    ["cursor-native", ["default", "auto-review", "plan", "ask", "yolo"], "default"],
    ["antigravity-native", ["default", "skip"], "default"],
    ["devin-native", ["normal", "accept-edits", "smart", "dangerous"], "normal"],
    ["unknown-harness", [], null],
    [null, [], null],
    [undefined, [], null],
  ] as const)(
    "returns the create-time permission vocabulary and default for %s",
    (harness, values, defaultMode) => {
      const options = nativePermissionOptions(harness);
      expect(options.map((option) => option.value).sort()).toEqual([...values].sort());
      expect(nativeDefaultPermissionMode(harness)).toBe(defaultMode);
    },
  );
});

describe("permissionModeConcept", () => {
  it("maps Claude and Codex vocabularies onto shared concepts", () => {
    expect(permissionModeConcept("claude-native", "default")).toBe("manual");
    expect(permissionModeConcept("claude-native", "plan")).toBe("read-only");
    expect(permissionModeConcept("codex-native", "default")).toBe("manual");
    expect(permissionModeConcept("codex-native", "ask-for-approval")).toBe("manual");
    expect(permissionModeConcept("codex-native", "approve-for-me")).toBe("automatic");
    expect(permissionModeConcept("codex-native", "read-only")).toBe("read-only");
    expect(permissionModeConcept("codex-native", "full-access")).toBe("full-access");
    expect(permissionModeConcept("codex-native", "bypass")).toBe("full-access");
  });

  it("supports native harness aliases", () => {
    expect(permissionModeConcept("native-codex", "read-only")).toBe("read-only");
    expect(permissionModeConcept("native-agy", "skip")).toBe("full-access");
  });

  it("canonicalizes reversed native harness aliases", () => {
    expect(canonicalNativeHarness("native-claude")).toBe("claude-native");
    expect(canonicalNativeHarness("native-codex")).toBe("codex-native");
    expect(canonicalNativeHarness("native-pi")).toBe("pi-native");
    expect(canonicalNativeHarness("opencode-native")).toBe("opencode-native");
  });

  it("maps native aliases to canonical host account keys", () => {
    expect(harnessAccountKey("codex-native")).toBe("codex");
    expect(harnessAccountKey("native-claude")).toBe("claude");
    expect(harnessAccountKey("pi-native")).toBe("pi");
    expect(harnessAccountKey("opencode-native")).toBe("opencode");
  });

  it("falls back safely for missing or future values", () => {
    expect(permissionModeConcept(null, "default")).toBe("default");
    expect(permissionModeConcept("codex-native", "future-mode")).toBe("default");
  });
});

describe("automaticApprovalSeedMode", () => {
  it.each([
    ["claude-native", undefined, "auto"],
    ["claude-native", "default", "auto"],
    ["claude-native", "plan", null],
    ["codex-native", "default", "approve-for-me"],
    ["codex-native", "bypass", null],
    ["cursor-native", undefined, "auto-review"],
    ["devin-native", "normal", "smart"],
    ["claude-native", "retired-mode", "auto"],
    ["antigravity-native", undefined, null],
    ["constructor", undefined, null],
  ])("seeds %s (remembered %s) with %s", (harness, remembered, expected) => {
    expect(automaticApprovalSeedMode(harness, remembered)).toBe(expected);
  });

  it("offers only modes the harness lists and that keep approval", () => {
    for (const [harness, mode] of Object.entries(AUTOMATIC_REVIEW_MODE_BY_HARNESS)) {
      expect(APPROVAL_SKIPPING_PERMISSION_MODES.has(mode)).toBe(false);
      expect(nativePermissionOptions(harness).map((option) => option.value)).toContain(mode);
    }
  });
});
