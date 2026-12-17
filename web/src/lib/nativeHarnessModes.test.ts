// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  canonicalNativeHarness,
  harnessAccountKey,
  nativeDefaultPermissionMode,
  GENIE_PERMISSION_MODES,
  genieAllowedPermissionMode,
  genieLaunchArgs,
  NEW_AUTOMATION_PERMISSION_MODES,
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
    ["genie", ["ask-for-approval", "approve-for-me", "full-access"], "full-access"],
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

describe("GENIE_PERMISSION_MODES", () => {
  it("sends every mode's flag, Full Access included, so an unset mode is never Full Access", () => {
    const flags = Object.fromEntries(GENIE_PERMISSION_MODES.map((mode) => [mode.value, mode.args]));
    expect(flags).toEqual({
      "ask-for-approval": ["--genie-permission-mode", "ask-for-approval"],
      "approve-for-me": ["--genie-permission-mode", "approve-for-me"],
      "full-access": ["--genie-permission-mode", "full-access"],
    });
  });
});

describe("NEW_AUTOMATION_PERMISSION_MODES", () => {
  it("defaults a new Genie automation to Approve for me, like codex-native", () => {
    expect(NEW_AUTOMATION_PERMISSION_MODES.genie).toBe("approve-for-me");
  });

  it("names Full Access as Genie's default, the mode an unflagged session runs in", () => {
    expect(nativeDefaultPermissionMode("genie")).toBe("full-access");
  });
});

describe("genieLaunchArgs", () => {
  it("sends Ask for approval for a value that isn't a Genie row, since no flag is Full Access", () => {
    expect(genieLaunchArgs("default")).toEqual(["--genie-permission-mode", "ask-for-approval"]);
    expect(genieLaunchArgs("read-only")).toEqual(["--genie-permission-mode", "ask-for-approval"]);
    expect(genieLaunchArgs("full-access")).toEqual(["--genie-permission-mode", "full-access"]);
  });
});

describe("genieAllowedPermissionMode", () => {
  const fullAccess = { "full-access": "Your Genie admin policy doesn't allow full access" };

  it("keeps a mode the host's policy allows", () => {
    expect(genieAllowedPermissionMode("full-access", {})).toBe("full-access");
    expect(genieAllowedPermissionMode("approve-for-me", fullAccess)).toBe("approve-for-me");
  });

  it("moves a forbidden mode to the first allowed one in picker order", () => {
    expect(genieAllowedPermissionMode("full-access", fullAccess)).toBe("ask-for-approval");
    expect(
      genieAllowedPermissionMode("full-access", {
        ...fullAccess,
        "ask-for-approval": "Your Genie admin policy requires Genie's reviewer",
      }),
    ).toBe("approve-for-me");
  });

  it("keeps the mode when the policy forbids every one, and the runner narrows it", () => {
    const all = Object.fromEntries(GENIE_PERMISSION_MODES.map((mode) => [mode.value, "no"]));
    expect(genieAllowedPermissionMode("full-access", all)).toBe("full-access");
  });
});
