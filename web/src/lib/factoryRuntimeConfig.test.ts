import { describe, expect, it } from "vitest";

import { factoryRuntimeConfigChanged, factoryRuntimeConfigIssue } from "./factoryRuntimeConfig";
import type { ProjectConfig } from "./projectsApi";

describe("factoryRuntimeConfigChanged", () => {
  const before: ProjectConfig = {
    host_type: "managed",
    host_id: "__sandbox__",
    sandbox_provider: "modal",
    workspace: "/repo",
  };

  it.each([
    ["identical config", before, false],
    ["provider", { ...before, sandbox_provider: "daytona" }, true],
    ["host type", { ...before, host_type: undefined }, true],
    ["host id", { ...before, host_id: "host_1" }, true],
    ["workspace", { ...before, workspace: "/other" }, true],
    ["unrelated field", { ...before, use_worktree: true }, false],
  ])("detects changes to %s", (_name, after, expected) => {
    expect(factoryRuntimeConfigChanged(before, after)).toBe(expected);
  });
});

describe("factoryRuntimeConfigIssue", () => {
  it.each([
    ["relative/path", "workspace_relative"],
    ["C:repo", "workspace_relative"],
    ["/home/you/project", null],
    ["C:/repo", null],
    ["C:\\repo", null],
  ])("classifies workspace %s as %s", (workspace, issueCode) => {
    expect(factoryRuntimeConfigIssue({ host_id: "host_1", workspace })?.code ?? null).toBe(
      issueCode,
    );
  });
});
