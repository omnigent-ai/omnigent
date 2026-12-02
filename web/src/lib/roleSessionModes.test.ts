import { describe, expect, it } from "vitest";
import { nativePermissionOptions } from "./nativeHarnessModes";
import { PROJECT_IDENTITY_LABEL_KEY } from "./personaAvatar";
import { isProjectRoleSession, withoutApprovalSkippingModes } from "./roleSessionModes";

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
