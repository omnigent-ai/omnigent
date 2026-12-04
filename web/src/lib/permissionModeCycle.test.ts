// @vitest-environment node
import { describe, expect, it } from "vitest";

import { CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES } from "./claudePermissionMode";
import { CODEX_NATIVE_RUNTIME_APPROVAL_PRESETS } from "./codexApprovalMode";
import {
  APPROVAL_SKIPPING_PERMISSION_MODES,
  DEVIN_NATIVE_PERMISSION_MODES,
} from "./nativeHarnessModes";
import {
  isPermissionModeCycleKey,
  nextCycledPermissionMode,
  nextPermissionModePress,
  permissionChip,
  permissionChipKind,
} from "./permissionModeCycle";

const key = (overrides: Partial<Parameters<typeof isPermissionModeCycleKey>[0]> = {}) => ({
  key: "Tab",
  shiftKey: true,
  ctrlKey: false,
  metaKey: false,
  altKey: false,
  nativeEvent: {},
  ...overrides,
});

describe("isPermissionModeCycleKey", () => {
  it("matches only a bare Shift+Tab", () => {
    expect(isPermissionModeCycleKey(key())).toBe(true);
    expect(isPermissionModeCycleKey(key({ shiftKey: false }))).toBe(false);
    expect(isPermissionModeCycleKey(key({ ctrlKey: true }))).toBe(false);
    expect(isPermissionModeCycleKey(key({ metaKey: true }))).toBe(false);
    expect(isPermissionModeCycleKey(key({ altKey: true }))).toBe(false);
    expect(isPermissionModeCycleKey(key({ key: "Enter" }))).toBe(false);
    expect(isPermissionModeCycleKey(key({ nativeEvent: { isComposing: true } }))).toBe(false);
    expect(isPermissionModeCycleKey(key({ nativeEvent: { keyCode: 229 } }))).toBe(false);
  });
});

/** Walk the cycle from *start* and return the modes visited, in order. */
function lap(options: readonly { value: string }[], start: string) {
  const visited: (string | null)[] = [start];
  let current: string | null = start;
  for (let press = 0; press < options.length; press += 1) {
    current = nextCycledPermissionMode(options, current);
    visited.push(current);
  }
  return visited;
}

describe("nextCycledPermissionMode", () => {
  it.each([
    {
      harness: "Claude",
      options: CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES,
      modes: ["default", "auto", "acceptEdits", "plan", "default"],
    },
    {
      harness: "Codex",
      options: CODEX_NATIVE_RUNTIME_APPROVAL_PRESETS,
      modes: ["ask-for-approval", "approve-for-me", "full-access", "ask-for-approval"],
    },
    {
      harness: "Devin",
      options: DEVIN_NATIVE_PERMISSION_MODES,
      modes: ["normal", "accept-edits", "smart", "dangerous", "normal"],
    },
  ])("cycles every $harness menu option in order and wraps", ({ options, modes }) => {
    expect(lap(options, modes[0]!)).toEqual(modes);
  });

  it("includes newly offered menu modes without needing a separate classification", () => {
    const options = [{ value: "default" }, { value: "new-mode" }];
    expect(lap(options, "default")).toEqual(["default", "new-mode", "default"]);
  });

  it("starts from the top of the menu when the current mode is unknown", () => {
    expect(nextCycledPermissionMode(CODEX_NATIVE_RUNTIME_APPROVAL_PRESETS, null)).toBe(
      "ask-for-approval",
    );
    expect(nextCycledPermissionMode(CODEX_NATIVE_RUNTIME_APPROVAL_PRESETS, "read-only")).toBe(
      "ask-for-approval",
    );
  });

  it("resumes past a failed attempt without returning to the selected mode", () => {
    expect(
      nextCycledPermissionMode(
        CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES,
        "auto",
        new Set(["default"]),
      ),
    ).toBe("acceptEdits");
    expect(
      nextCycledPermissionMode(
        CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES,
        "plan",
        new Set(["default"]),
      ),
    ).toBe("auto");
  });

  it("returns null when no other mode is reachable", () => {
    expect(
      nextCycledPermissionMode(
        CODEX_NATIVE_RUNTIME_APPROVAL_PRESETS,
        "ask-for-approval",
        new Set(["approve-for-me", "full-access"]),
      ),
    ).toBe(null);
    expect(nextCycledPermissionMode([{ value: "default" }], "default")).toBe(null);
    expect(nextCycledPermissionMode([], "default")).toBe(null);
  });
});

describe("nextPermissionModePress", () => {
  const miss = { sessionId: "session-a", from: "default", past: "auto" };

  it("continues past the mode a missed press tried, on the same session only", () => {
    const options = CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES;
    expect(nextPermissionModePress(options, "default", "session-a", miss)).toBe("acceptEdits");
    expect(nextPermissionModePress(options, "default", "session-b", miss)).toBe("auto");
    expect(nextPermissionModePress(options, "plan", "session-a", miss)).toBe("default");
  });

  it("retries the missed mode when it is the only one reachable", () => {
    const options = [{ value: "default" }, { value: "auto" }];
    expect(nextPermissionModePress(options, "default", "session-a", miss)).toBe("auto");
  });
});

describe("permissionChipKind", () => {
  it.each([
    ["claude-native", "claude"],
    ["codex-native", "codex"],
    ["devin-native", "devin"],
    ["cursor-native", null],
    ["pi-native", null],
    ["claude-sdk", null],
  ])("uses a custom agent's %s harness for live permission controls", (harness, kind) => {
    expect(permissionChipKind({ labels: {}, harness })).toBe(kind);
    expect(permissionChipKind({ labels: {}, harness, parentSessionId: "parent" })).toBeNull();
    expect(
      permissionChipKind({ labels: { "omnigent.wrapper": "codex-native-ui-subagent" }, harness }),
    ).toBeNull();
  });

  it.each([
    ["claude-code-native-ui", "claude"],
    ["devin-native-ui", "devin"],
    ["codex-native-ui", "codex"],
    ["cursor-native-ui", null],
  ])("maps the %s wrapper to %s", (wrapper, kind) => {
    expect(permissionChipKind({ labels: { "omnigent.wrapper": wrapper } })).toBe(kind);
  });

  it("has no chip without a known wrapper or harness", () => {
    expect(permissionChipKind({ labels: {} })).toBeNull();
  });
});

describe("permissionChip", () => {
  it("uses each harness's vocabulary and labels its current mode", () => {
    expect(permissionChip("claude", "plan", "")).toEqual({
      options: CLAUDE_NATIVE_SWITCHABLE_PERMISSION_MODES,
      value: "plan",
      label: "Plan",
    });
    expect(permissionChip("codex", "", "approve-for-me")).toEqual({
      options: CODEX_NATIVE_RUNTIME_APPROVAL_PRESETS,
      value: "approve-for-me",
      label: "Approve for me",
    });
    expect(permissionChip("devin", "smart", "")).toMatchObject({
      options: DEVIN_NATIVE_PERMISSION_MODES,
      value: "smart",
    });
  });

  it("shows an unknown Devin mode as its raw value", () => {
    expect(permissionChip("devin", "custom", "").label).toBe("custom");
  });

  it.each(["claude", "codex", "devin"] as const)(
    "offers a %s Lead or role session no mode that skips approvals, but keeps auto",
    (kind) => {
      const all = permissionChip(kind, "bypassPermissions", "full-access");
      const role = permissionChip(kind, "bypassPermissions", "full-access", true);
      const values = role.options.map((option) => option.value);
      expect(values.some((value) => APPROVAL_SKIPPING_PERMISSION_MODES.has(value))).toBe(false);
      expect(values).toEqual(
        all.options
          .map((option) => option.value)
          .filter((value) => !APPROVAL_SKIPPING_PERMISSION_MODES.has(value)),
      );
      // A session already running in a skip mode keeps showing it until it restarts.
      expect(role.value).toBe(all.value);
    },
  );
});
