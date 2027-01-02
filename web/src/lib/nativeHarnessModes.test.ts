// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  ACP_DEFAULT_PERMISSION_MODE,
  acpPermissionOptions,
  canonicalNativeHarness,
  genieCreatePermissionMode,
  harnessAccountKey,
  nativeDefaultPermissionMode,
  nativePermissionOptions,
  permissionModeConcept,
} from "./nativeHarnessModes";

describe("genieCreatePermissionMode", () => {
  it.each([
    ["ask-for-approval", "ask-for-approval"],
    ["approve-for-me", "approve-for-me"],
    ["full-access", undefined],
    // Codex values share the picker state; they ask rather than run with full access.
    ["default", "ask-for-approval"],
    ["read-only", "ask-for-approval"],
  ])("maps %s to %s", (mode, expected) => {
    expect(genieCreatePermissionMode(mode)).toBe(expected);
  });
});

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
    [
      "genie",
      ["ask-for-approval", "approve-for-me", "full-access"],
      "full-access",
      {
        "ask-for-approval": ["--genie-permission-mode", "ask-for-approval"],
        "approve-for-me": ["--genie-permission-mode", "approve-for-me"],
        "full-access": ["--genie-permission-mode", "full-access"],
      },
    ],
    ["unknown-harness", [], null],
    [null, [], null],
    [undefined, [], null],
  ] as const)(
    "returns the create-time permission vocabulary and default for %s",
    (harness, values, defaultMode, flags?: Readonly<Record<string, readonly string[]>>) => {
      const options = nativePermissionOptions(harness);
      expect(options.map((option) => option.value).sort()).toEqual([...values].sort());
      expect(nativeDefaultPermissionMode(harness)).toBe(defaultMode);
      if (flags) {
        const args = options.map((option) => [option.value, "args" in option ? option.args : null]);
        expect(Object.fromEntries(args)).toEqual(flags);
      }
    },
  );
});

describe("acpPermissionOptions", () => {
  it("offers the antigravity-acp session modes, with the default first", () => {
    const options = acpPermissionOptions("antigravity-acp");
    expect(options.map((option) => option.value)).toEqual([
      "default",
      "acceptEdits",
      "plan",
      "bypassPermissions",
    ]);
    expect(options[0]?.value).toBe(ACP_DEFAULT_PERMISSION_MODE);
    expect(options.every((option) => option.args.length === 0)).toBe(true);
  });

  it("offers nothing for a harness without a session mode, and keeps native lists unchanged", () => {
    expect(acpPermissionOptions("claude-sdk")).toEqual([]);
    expect(acpPermissionOptions(null)).toEqual([]);
    expect(nativePermissionOptions("antigravity-acp")).toEqual([]);
  });
});

describe("permissionModeConcept", () => {
  it("maps antigravity-acp modes onto shared concepts", () => {
    expect(permissionModeConcept("antigravity-acp", "default")).toBe("manual");
    expect(permissionModeConcept("antigravity-acp", "acceptEdits")).toBe("edit-automatic");
    expect(permissionModeConcept("antigravity-acp", "plan")).toBe("read-only");
    expect(permissionModeConcept("antigravity-acp", "bypassPermissions")).toBe("full-access");
  });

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
    // A key inherited from Object.prototype is not an alias.
    expect(canonicalNativeHarness("constructor")).toBe("constructor");
    expect(harnessAccountKey("constructor")).toBe("constructor");
  });

  it("falls back safely for missing or future values", () => {
    expect(permissionModeConcept(null, "default")).toBe("default");
    expect(permissionModeConcept("codex-native", "future-mode")).toBe("default");
  });
});
