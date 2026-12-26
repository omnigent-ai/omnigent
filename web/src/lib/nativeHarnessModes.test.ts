// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  canonicalNativeHarness,
  genieCreatePermissionMode,
  harnessAccountKey,
  nativeDefaultPermissionMode,
  nativePermissionOptions,
  permissionModeConcept,
  agyToggleMode,
  scheduledPermissionOptions,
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

describe("Antigravity's New Chat toggle", () => {
  it("lists agy's own mode only for automations, where Default names it", () => {
    expect(scheduledPermissionOptions("antigravity-native").map(({ value }) => value)).toEqual([
      "default",
      "request-review",
      "skip",
    ]);
    expect(scheduledPermissionOptions("codex-native")).toEqual(
      nativePermissionOptions("codex-native"),
    );
  });

  it.each([
    ["skip", "skip"],
    ["request-review", "request-review"],
    // A draft from before Ask every time pinned Request review, or a project's fallback.
    ["default", "request-review"],
    ["auto", "request-review"],
    [undefined, "request-review"],
  ])("holds %s as %s", (mode, expected) => {
    expect(agyToggleMode(mode)).toBe(expected);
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
    ["antigravity-native", ["request-review", "skip"], "default"],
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
    // A key inherited from Object.prototype is not an alias.
    expect(canonicalNativeHarness("constructor")).toBe("constructor");
    expect(harnessAccountKey("constructor")).toBe("constructor");
  });

  it("falls back safely for missing or future values", () => {
    expect(permissionModeConcept(null, "default")).toBe("default");
    expect(permissionModeConcept("codex-native", "future-mode")).toBe("default");
  });
});
