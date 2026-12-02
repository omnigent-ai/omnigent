import { describe, expect, it } from "vitest";
import { nativePermissionOptions } from "./nativeHarnessModes";
import { PROJECT_IDENTITY_LABEL_KEY } from "./personaAvatar";
import {
  isProjectRoleSession,
  leadManualModeLaunchArgs,
  withoutApprovalSkippingModes,
} from "./roleSessionModes";

describe("withoutApprovalSkippingModes", () => {
  it.each([
    ["claude-native", "bypassPermissions", "auto"],
    ["codex-native", "bypass", "approve-for-me"],
    ["cursor-native", "yolo", "auto-review"],
    ["antigravity-native", "skip", "default"],
    ["devin-native", "dangerous", "smart"],
  ])("drops %s's %s but keeps %s", (harness, skipping, kept) => {
    const values = withoutApprovalSkippingModes(nativePermissionOptions(harness)).map(
      (option) => option.value,
    );
    expect(values).not.toContain(skipping);
    expect(values).toContain(kept);
  });
});

describe("isProjectRoleSession", () => {
  it("knows a project's Lead and its roles, and nothing else", () => {
    expect(isProjectRoleSession({ projectMainSession: true, labels: {} })).toBe(true);
    expect(isProjectRoleSession({ labels: { [PROJECT_IDENTITY_LABEL_KEY]: "role-1" } })).toBe(true);
    expect(isProjectRoleSession({ projectMainSession: false, labels: {} })).toBe(false);
    expect(isProjectRoleSession(null)).toBe(false);
  });
});

describe("leadManualModeLaunchArgs", () => {
  it("names a Lead's manual picks, since the server starts a Lead that names none in auto", () => {
    expect(leadManualModeLaunchArgs({ claudeMode: "default", codexMode: null })).toEqual([
      "--permission-mode",
      "default",
    ]);
    expect(leadManualModeLaunchArgs({ claudeMode: null, codexMode: "default" })).toEqual([
      "--sandbox",
      "workspace-write",
      "--ask-for-approval",
      "on-request",
      "-c",
      'approvals_reviewer="user"',
    ]);
  });

  it("leaves other picks to their own args", () => {
    expect(leadManualModeLaunchArgs({ claudeMode: "auto", codexMode: null })).toBeNull();
    expect(leadManualModeLaunchArgs({ claudeMode: null, codexMode: "read-only" })).toBeNull();
    expect(leadManualModeLaunchArgs({ claudeMode: null, codexMode: null })).toBeNull();
  });
});
