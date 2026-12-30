// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  canonicalNativeHarness,
  genieCreatePermissionMode,
  harnessAccountKey,
  inheritedPermissionMode,
  inheritedPermissionModeForSession,
  sessionPermissionMode,
  CODEX_NATIVE_APPROVAL_MODES,
  type SessionPermissionSource,
  nativeDefaultPermissionMode,
  nativePermissionOptions,
  permissionModeConcept,
} from "./nativeHarnessModes";

describe("sessionPermissionMode", () => {
  const claudeLabel = "omnigent.claude_native.permission_mode";
  const codexLabel = "omnigent.codex_native.approval_mode";
  const bypassLabel = "omnigent.codex_native.bypass_sandbox";

  it.each(["default", "auto", "acceptEdits", "plan"])("prefers Claude's live %s mode", (mode) => {
    expect(
      sessionPermissionMode({
        harness: "native-claude",
        labels: { [claudeLabel]: mode },
        terminalLaunchArgs: ["--permission-mode", "bypassPermissions"],
      }),
    ).toEqual({ harness: "claude-native", mode });
  });

  it("uses a safe Claude default when the pane is unreadable", () => {
    expect(
      sessionPermissionMode({
        harness: "claude-native",
        labels: { [claudeLabel]: "unknown" },
        terminalLaunchArgs: ["--dangerously-skip-permissions"],
      }),
    ).toEqual({ harness: "claude-native", mode: "default" });
  });

  it.each(["bypassPermissions", "dontAsk", "future"])(
    "does not trust a planted Claude %s label",
    (mode) => {
      expect(
        sessionPermissionMode({ harness: "claude-native", labels: { [claudeLabel]: mode } }),
      ).toBeNull();
      expect(
        sessionPermissionMode({
          harness: "claude-native",
          labels: { [claudeLabel]: mode },
          terminalLaunchArgs: ["--permission-mode", "plan"],
        }),
      ).toEqual({ harness: "claude-native", mode: "plan" });
    },
  );

  it.each([
    [["--permission-mode", "auto", "--permission-mode=plan"], "plan"],
    [["--permission-mode=plan", "--permission-mode", "dontAsk"], "dontAsk"],
    [["--dangerously-skip-permissions", "--permission-mode=plan"], "bypassPermissions"],
    [["--permission-mode", "future"], null],
    [["--permission-mode"], null],
    [["--", "--dangerously-skip-permissions"], null],
    [["--permission-mode=auto", "--", "--permission-mode=plan"], "auto"],
  ] as const)("reads Claude launch args %j", (terminalLaunchArgs, mode) => {
    expect(sessionPermissionMode({ harness: "claude-native", terminalLaunchArgs })).toEqual(
      mode === null ? null : { harness: "claude-native", mode },
    );
  });

  it.each(CODEX_NATIVE_APPROVAL_MODES.filter(({ args }) => args.length > 0))(
    "reads the Codex $value launch preset",
    ({ value: mode, args }) => {
      expect(sessionPermissionMode({ harness: "codex-native", terminalLaunchArgs: args })).toEqual({
        harness: "codex-native",
        mode,
      });
    },
  );

  it.each([
    [
      ["-s", "workspace-write", "-a", "on-request", "--config", 'approvals_reviewer="auto_review"'],
      "approve-for-me",
    ],
    [
      [
        "--sandbox=workspace-write",
        "--ask-for-approval=on-request",
        "-c=approvals_reviewer='user'",
      ],
      "ask-for-approval",
    ],
    [["--config=sandbox_mode=read-only", "-c", 'approval_policy="on-request"'], "read-only"],
    [["-s=danger-full-access", "-a=never"], "full-access"],
    [
      [
        "-c=sandbox_mode=danger-full-access",
        "-c=sandbox_mode=read-only",
        "-c=approval_policy=never",
        "-c=approval_policy=on-request",
      ],
      "read-only",
    ],
    [["--dangerously-bypass-approvals-and-sandbox"], "bypass"],
    [["--", "--dangerously-bypass-approvals-and-sandbox"], null],
    [[], null],
  ] as const)("reads equivalent Codex launch args %j", (terminalLaunchArgs, mode) => {
    expect(sessionPermissionMode({ harness: "codex-native", terminalLaunchArgs })).toEqual(
      mode === null ? null : { harness: "codex-native", mode },
    );
  });

  it.each([
    [{ [bypassLabel]: "1" }, [], "bypass"],
    [{ [bypassLabel]: "1", [codexLabel]: "full-access" }, [], "bypass"],
    [{ [bypassLabel]: "1", [codexLabel]: "bypass" }, [], "bypass"],
    [{ [codexLabel]: "full-access" }, [], null],
    [{ [codexLabel]: "bypass" }, [], null],
    [{ [codexLabel]: "approve-for-me" }, [], "approve-for-me"],
    [{ [codexLabel]: "read-only" }, [], "read-only"],
    [{ [codexLabel]: "ask-for-approval" }, [], "ask-for-approval"],
    [{ [codexLabel]: "full-access" }, ["-s", "danger-full-access", "-a", "never"], "full-access"],
    [{ [codexLabel]: "read-only" }, ["-s", "danger-full-access", "-a", "never"], null],
    [{ [codexLabel]: "full-access" }, ["-s", "read-only", "-a", "on-request"], null],
    [{ [codexLabel]: "read-only" }, ["-s", "read-only", "-a", "on-request"], "read-only"],
    [{ [codexLabel]: "future" }, ["-s", "read-only", "-a", "on-request"], "read-only"],
    [{ [bypassLabel]: "1", [codexLabel]: "approve-for-me" }, [], null],
    [{ [codexLabel]: "approve-for-me" }, ["--profile", "strict"], null],
  ] as const)("checks Codex reported labels %j against %j", (labels, terminalLaunchArgs, mode) => {
    expect(sessionPermissionMode({ harness: "codex-native", labels, terminalLaunchArgs })).toEqual(
      mode === null ? null : { harness: "codex-native", mode },
    );
  });

  it.each([
    ["cursor-native", ["--auto-review"], "auto-review"],
    ["cursor-native", ["--mode", "plan"], "plan"],
    ["cursor-native", ["--mode=ask"], "ask"],
    ["cursor-native", ["--yolo"], "yolo"],
    ["antigravity-native", ["--dangerously-skip-permissions"], "skip"],
    ["devin-native", ["--permission-mode=normal"], "normal"],
    ["devin-native", ["--permission-mode", "accept-edits"], "accept-edits"],
    ["devin-native", ["--permission-mode", "smart"], "smart"],
    ["devin-native", ["--permission-mode=smart", "--permission-mode=dangerous"], "dangerous"],
    ["genie", ["--genie-permission-mode", "ask-for-approval"], "ask-for-approval"],
    ["genie", ["--genie-permission-mode=approve-for-me"], "approve-for-me"],
    [
      "genie",
      ["--genie-permission-mode=ask-for-approval", "--genie-permission-mode=full-access"],
      "full-access",
    ],
  ] as const)("reads %s launch args %j", (harness, terminalLaunchArgs, mode) => {
    expect(sessionPermissionMode({ harness, terminalLaunchArgs })).toEqual({ harness, mode });
    expect(
      sessionPermissionMode({ harness, terminalLaunchArgs: ["--", ...terminalLaunchArgs] }),
    ).toBeNull();
  });

  it.each([
    "claude-native",
    "cursor-native",
    "antigravity-native",
    "devin-native",
    "genie",
    "unknown",
  ])("does not guess an unflagged %s session mode", (harness) => {
    expect(sessionPermissionMode({ harness })).toBeNull();
  });

  it("resolves the existing native wrapper registry, but prefers an explicit harness", () => {
    const session: SessionPermissionSource = {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      terminalLaunchArgs: ["--permission-mode=plan"],
    };
    expect(sessionPermissionMode(session)).toEqual({ harness: "claude-native", mode: "plan" });
    expect(sessionPermissionMode({ ...session, harness: "genie" })).toBeNull();
    expect(sessionPermissionMode(null)).toBeNull();
    expect(sessionPermissionMode(undefined)).toBeNull();
  });
});

describe("inheritedPermissionMode", () => {
  it.each([
    "claude-native",
    "codex-native",
    "cursor-native",
    "antigravity-native",
    "devin-native",
    "genie",
  ])("keeps every same-harness %s mode exactly", (harness) => {
    for (const { value } of nativePermissionOptions(harness)) {
      expect(inheritedPermissionMode(harness, value, harness)).toBe(value);
    }
  });

  it.each([
    ["native-claude", "auto", "native-codex", "approve-for-me"],
    ["claude-native", "bypassPermissions", "codex-native", "full-access"],
    ["codex-native", "bypass", "claude-native", "bypassPermissions"],
    ["codex-native", "full-access", "cursor-native", "yolo"],
    ["claude-native", "plan", "cursor-native", "plan"],
    ["cursor-native", "ask", "claude-native", "plan"],
    ["claude-native", "default", "codex-native", "ask-for-approval"],
    ["genie", "ask-for-approval", "claude-native", "default"],
    ["claude-native", "acceptEdits", "devin-native", "accept-edits"],
    ["devin-native", "smart", "genie", "approve-for-me"],
    ["devin-native", "dangerous", "antigravity-native", "skip"],
    ["antigravity-native", "skip", "genie", "full-access"],
    ["claude-native", "dontAsk", "codex-native", null],
    ["claude-native", "default", "devin-native", null],
    ["codex-native", "default", "claude-native", null],
    ["cursor-native", "default", "claude-native", null],
    ["antigravity-native", "default", "claude-native", null],
    ["devin-native", "normal", "claude-native", null],
    ["genie", "ask-for-approval", "cursor-native", null],
    ["claude-native", "auto", "antigravity-native", null],
    ["claude-native", "future", "claude-native", null],
    ["unknown", "auto", "claude-native", null],
    ["claude-native", "auto", "unknown", null],
    ["claude-native", "auto", null, null],
    ["claude-native", "auto", undefined, null],
  ] as const)("maps %s %s to %s as %s", (source, mode, target, expected) => {
    expect(inheritedPermissionMode(source, mode, target)).toBe(expected);
  });
});

describe("inheritedPermissionModeForSession", () => {
  it("combines confirmed source mode extraction and target mapping", () => {
    expect(
      inheritedPermissionModeForSession(
        { harness: "claude-native", terminalLaunchArgs: ["--permission-mode=auto"] },
        "codex-native",
      ),
    ).toBe("approve-for-me");
    expect(
      inheritedPermissionModeForSession(
        {
          harness: "claude-native",
          labels: { "omnigent.claude_native.permission_mode": "bypassPermissions" },
        },
        "codex-native",
      ),
    ).toBeNull();
    expect(inheritedPermissionModeForSession(null, "codex-native")).toBeNull();
  });
});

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
