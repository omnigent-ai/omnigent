import { describe, expect, it } from "vitest";

import { factoryRuntimeConfigIssue } from "./factoryRuntimeConfig";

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
