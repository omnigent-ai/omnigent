import { describe, expect, it } from "vitest";

import type { ElicitationRequest } from "./events";
import { approvalActionSummary, bashCommandOf } from "./approvalSubject";

function elicitationWithPreview(contentPreview: string): ElicitationRequest {
  return {
    type: "elicitation_request",
    elicitationId: "elic_test",
    message: "Claude wants to call **Bash**",
    requestedSchema: {},
    mode: "form",
    phase: "pre_tool_use",
    policyName: "claude_native_permission",
    contentPreview,
    askUserQuestion: null,
    exitPlanMode: null,
    fileEdit: null,
    codexCommand: null,
    allowAllEdits: false,
    allowAutoMode: false,
    permissionDirectories: undefined,
    rememberScope: null,
    codexPersistModes: [],
    agyPermission: null,
    targetSessionId: null,
    url: null,
    status: "pending",
    response: null,
  } as unknown as ElicitationRequest;
}

describe("bashCommandOf", () => {
  it("returns a complete command with its newlines decoded", () => {
    const preview =
      'Bash({"command": "git add .\\ngit commit -m \\"wip\\"", "description": "Save"})';

    expect(bashCommandOf(preview)).toEqual({
      command: 'git add .\ngit commit -m "wip"',
      truncated: false,
    });
  });

  it("keeps the text of a preview cut inside the command and marks it truncated", () => {
    const preview = 'Bash({"command": "echo one\\ntwo and more and more and';

    expect(bashCommandOf(preview)).toEqual({
      command: "echo one\ntwo and more and more and",
      truncated: true,
    });
  });

  it("leaves out a trailing lone backslash, which may start a cut escape", () => {
    const preview = 'Bash({"command": "printf a\\';

    expect(bashCommandOf(preview)).toEqual({ command: "printf a", truncated: true });
  });

  it("drops an incomplete unicode escape at the cut", () => {
    const preview = 'Bash({"command": "echo \\u00';

    expect(bashCommandOf(preview)).toEqual({ command: "echo ", truncated: true });
  });

  it("reports an empty command when the cut came before the command field", () => {
    const preview = 'Bash({"description": "Lists the files in the';

    expect(bashCommandOf(preview)).toEqual({ command: "", truncated: true });
  });

  it("accepts a complete preview whose closing paren was cut away", () => {
    expect(bashCommandOf('Bash({"command": "ls"}')).toEqual({
      command: "ls",
      truncated: false,
    });
  });

  it("returns null for other tools and for Bash input without a command string", () => {
    expect(bashCommandOf('Edit({"file_path": "/repo/a.py"})')).toBeNull();
    expect(bashCommandOf('Bash({"command": 3})')).toBeNull();
    expect(bashCommandOf("rm -rf /tmp/cache")).toBeNull();
  });
});

describe("approvalActionSummary", () => {
  it("names the tool and the command's first line", () => {
    const summary = approvalActionSummary(
      elicitationWithPreview('Bash({"command": "git push origin release\\n# later"})'),
    );

    expect(summary).toBe("Bash · git push origin release");
  });

  it("shortens a long first line with an ellipsis", () => {
    const longCommand = "echo " + "x".repeat(200);
    const summary = approvalActionSummary(
      elicitationWithPreview(`Bash({"command": "${longCommand}"})`),
    );

    expect(summary?.startsWith("Bash · echo ")).toBe(true);
    expect(summary?.endsWith("…")).toBe(true);
    expect(summary!.length).toBeLessThanOrEqual("Bash · ".length + 80);
  });

  it("falls back to the tool name when the command is empty", () => {
    expect(approvalActionSummary(elicitationWithPreview('Bash({"command": ""})'))).toBe("Bash");
  });

  it("returns null for prompts that are not Bash calls", () => {
    expect(approvalActionSummary(elicitationWithPreview("rm -rf /tmp/cache"))).toBeNull();
  });
});
