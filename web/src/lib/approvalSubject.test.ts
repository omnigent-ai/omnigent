import { describe, expect, it } from "vitest";

import type { ElicitationRequest } from "./events";
import {
  AGENT_PURPOSE_MAX_CHARS,
  approvalActionSummary,
  bashCommandOf,
  nativeBashApprovalFromWire,
  revealHiddenCharacters,
  sanitizeAgentText,
  shellCommandApprovalFromWire,
} from "./approvalSubject";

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
  it("returns a complete command with its newlines decoded and the other fields", () => {
    const preview =
      'Bash({"command": "git add .\\ngit commit -m \\"wip\\"", "description": "Save"})';

    expect(bashCommandOf(preview)).toEqual({
      command: 'git add .\ngit commit -m "wip"',
      commandTruncated: false,
      requestTruncated: false,
      fields: [{ name: "description", value: "Save" }],
      sandboxDisabled: false,
    });
  });

  it("keeps the text of a preview cut inside the command and marks it truncated", () => {
    const preview = 'Bash({"command": "echo one\\ntwo and more and more and';

    expect(bashCommandOf(preview)).toEqual({
      command: "echo one\ntwo and more and more and",
      commandTruncated: true,
      requestTruncated: true,
      fields: [],
      sandboxDisabled: false,
    });
  });

  it("reports a complete command as complete when only a later field was cut", () => {
    const subject = bashCommandOf('Bash({"command": "ls", "description": "Lists the fi');

    expect(subject).toMatchObject({
      command: "ls",
      commandTruncated: false,
      requestTruncated: true,
    });
  });

  it("leaves out a trailing lone backslash, which may start a cut escape", () => {
    const preview = 'Bash({"command": "printf a\\';

    expect(bashCommandOf(preview)).toMatchObject({ command: "printf a", commandTruncated: true });
  });

  it("drops an incomplete unicode escape at the cut", () => {
    const preview = 'Bash({"command": "echo \\u00';

    expect(bashCommandOf(preview)).toMatchObject({ command: "echo ", commandTruncated: true });
  });

  it("reports an empty command when the cut came before the command field", () => {
    const preview = 'Bash({"description": "Lists the files in the';

    expect(bashCommandOf(preview)).toMatchObject({ command: "", commandTruncated: true });
  });

  it("accepts a complete preview whose closing paren was cut away", () => {
    expect(bashCommandOf('Bash({"command": "ls"}')).toMatchObject({
      command: "ls",
      commandTruncated: false,
      requestTruncated: false,
    });
  });

  it("reports a request that turns the sandbox off, whole or cut", () => {
    expect(
      bashCommandOf('Bash({"command": "printf x", "dangerouslyDisableSandbox": true})'),
    ).toMatchObject({
      sandboxDisabled: true,
      fields: [{ name: "dangerouslyDisableSandbox", value: "true" }],
    });
    expect(bashCommandOf('Bash({"command": "ls", "dangerouslyDisableSandbox": true')).toMatchObject(
      { sandboxDisabled: true, requestTruncated: true },
    );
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

    expect(summary).toBe("Bash · git push origin release …");
  });

  it("names a single-line command without a more-lines marker", () => {
    expect(approvalActionSummary(elicitationWithPreview('Bash({"command": "ls -la"})'))).toBe(
      "Bash · ls -la",
    );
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

describe("approvalActionSummary for a policy shell prompt", () => {
  it("summarizes the structured command rather than the preview", () => {
    const elicitation = {
      ...elicitationWithPreview('{"command": "ignored"}'),
      shellCommand: {
        source: "policy" as const,
        command: "cd repo\ngit push origin main",
        purpose: null,
        cwd: null,
        fields: [],
        sandboxDisabled: false,
        targets: [],
        targetsOmitted: 0,
        trigger: null,
      },
    };
    expect(approvalActionSummary(elicitation)).toBe("Shell · cd repo …");
    const native = { ...elicitation.shellCommand, source: "native" as const };
    expect(approvalActionSummary({ ...elicitation, shellCommand: native })).toBe(
      "Bash · cd repo …",
    );
    // The collapsed row can't reorder or hide part of the command either.
    const disguised = { ...elicitation.shellCommand, command: "git push \u202e# safe\u200b" };
    expect(approvalActionSummary({ ...elicitation, shellCommand: disguised })).toBe(
      "Shell · git push ⟨U+202E⟩# safe⟨U+200B⟩",
    );
    const edged = { ...elicitation.shellCommand, command: `\ufeffls ${"x".repeat(72)}\u200b tail` };
    const summary = approvalActionSummary({ ...elicitation, shellCommand: edged })!;
    expect(summary.startsWith("Shell · ⟨U+FEFF⟩ls")).toBe(true);
    // Cut before the marker rather than inside it.
    expect(summary.endsWith("x…")).toBe(true);
  });
});

describe("sanitizeAgentText", () => {
  it.each([
    ["Push the fix branch", "Push the fix branch"],
    ["  Push\nthe\r\nfix\tbranch ", "Push the fix branch"],
    ["Routine cleanup\nPolicy: approved", "Routine cleanup Policy: approved"],
    ["safe\u202e)hsup tig(\u202c text", "safe)hsup tig( text"],
    ["a\u2066b\u2069c\u200bd\ufeffe", "abcde"],
    ["one\u2028two\u2029three\u001b[31m", "one two three [31m"],
    ["e\u0301\u0301\u0301\u0301x", "e\u0301\u0301x"],
    ["**bold** <img src=x onerror=alert(1)>", "**bold** <img src=x onerror=alert(1)>"],
    ["", null],
    ["\n\u200b ", null],
    [42, null],
    [null, null],
  ])("cleans %j", (raw, expected) => {
    expect(sanitizeAgentText(raw)).toBe(expected);
  });

  it("caps the length with an ellipsis", () => {
    const cleaned = sanitizeAgentText("word ".repeat(500));
    expect(cleaned).not.toBeNull();
    expect(Array.from(cleaned!).length).toBeLessThanOrEqual(AGENT_PURPOSE_MAX_CHARS);
    expect(cleaned!.endsWith("…")).toBe(true);
  });
});

describe("shellCommandApprovalFromWire", () => {
  it("keeps the command exactly and cleans only the purpose", () => {
    const command = "echo ok\ngit push\u202e # tail";
    expect(
      shellCommandApprovalFromWire({
        command,
        purpose: "Ship\nit",
        cwd: "/repo",
        other_arguments: { timeout: 30, dangerouslyDisableSandbox: true, workdir: "/repo" },
        targets: [
          { path: "/repo/out", resolved: true },
          { path: "$X" },
          { path: "/repo/out", resolved: true },
          { path: "" },
          "bad",
        ],
        targets_omitted: 2,
        trigger: { start: 8, end: 16 },
      }),
    ).toEqual({
      source: "policy",
      command,
      purpose: "Ship it",
      cwd: "/repo",
      fields: [
        { name: "timeout", value: "30" },
        { name: "dangerouslyDisableSandbox", value: "true" },
        { name: "workdir", value: "/repo" },
      ],
      sandboxDisabled: true,
      targets: [
        { path: "/repo/out", resolved: true },
        { path: "$X", resolved: false },
      ],
      targetsOmitted: 2,
      trigger: { start: 8, end: 16 },
    });
  });

  it.each([
    [{ start: 0, end: 0 }],
    [{ start: 3, end: 2 }],
    [{ start: -1, end: 2 }],
    [{ start: 0, end: 3 }],
    [{ start: 0.5, end: 2 }],
    [{ start: "0", end: 2 }],
    [[0, 2]],
  ])("drops a trigger outside the command: %j", (trigger) => {
    // "a🚀" is two code points, so end 2 fits and end 3 doesn't.
    expect(shellCommandApprovalFromWire({ command: "a🚀", trigger })?.trigger).toBeNull();
    expect(
      shellCommandApprovalFromWire({ command: "a🚀", trigger: { start: 1, end: 2 } })?.trigger,
    ).toEqual({ start: 1, end: 2 });
  });

  it.each([null, "git push", ["git push"], {}, { command: "" }, { command: 7 }])(
    "rejects %j",
    (raw) => {
      expect(shellCommandApprovalFromWire(raw)).toBeNull();
    },
  );

  it("defaults the optional fields", () => {
    expect(
      shellCommandApprovalFromWire({ command: "ls", cwd: "", purpose: 3, other_arguments: [1] }),
    ).toEqual({
      source: "policy",
      command: "ls",
      purpose: null,
      cwd: null,
      fields: [],
      sandboxDisabled: false,
      targets: [],
      targetsOmitted: 0,
      trigger: null,
    });
  });
});

describe("nativeBashApprovalFromWire", () => {
  it("reads a native Bash prompt's whole call, its description as the agent's purpose", () => {
    expect(
      nativeBashApprovalFromWire(
        "Bash",
        { command: "rm -rf out", description: "Clean\nup", timeout: 60 },
        "/repo",
      ),
    ).toEqual({
      source: "native",
      command: "rm -rf out",
      purpose: "Clean up",
      cwd: "/repo",
      fields: [{ name: "timeout", value: "60" }],
      sandboxDisabled: false,
      targets: [],
      targetsOmitted: 0,
      trigger: null,
    });
  });

  it.each([
    ["Edit", { command: "ls" }],
    ["Bash", null],
    ["Bash", ["ls"]],
    ["Bash", { command: "" }],
    ["Bash", { description: "no command" }],
    [undefined, { command: "ls" }],
  ])("ignores %j %j", (toolName, toolInput) => {
    expect(nativeBashApprovalFromWire(toolName, toolInput, "/repo")).toBeNull();
  });
});

describe("revealHiddenCharacters", () => {
  it("marks format, bidi, control and separator characters but keeps newlines and tabs", () => {
    expect(revealHiddenCharacters("a\u202eb\u2066c\u200bd\u001be\u2028f\n\tg")).toEqual({
      text: "a⟨U+202E⟩b⟨U+2066⟩c⟨U+200B⟩d⟨U+001B⟩e⟨U+2028⟩f\n\tg",
      revealed: true,
    });
  });

  it("leaves an ordinary command as it is, including CRLF line endings", () => {
    expect(revealHiddenCharacters("echo 'héllo' | wc -c\r\nls")).toEqual({
      text: "echo 'héllo' | wc -c\r\nls",
      revealed: false,
    });
  });

  it("marks look-alike spaces, fillers and a lone carriage return", () => {
    expect(revealHiddenCharacters("rm\u00a0-rf\u3000x\u3164y\rz").text).toBe(
      "rm⟨U+00A0⟩-rf⟨U+3000⟩x⟨U+3164⟩y⟨U+000D⟩z",
    );
  });
});
