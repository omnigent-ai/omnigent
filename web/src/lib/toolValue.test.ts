// @vitest-environment node
import { describe, expect, it } from "vitest";
import {
  contentEnvelopeText,
  humanizeKey,
  isProseText,
  isoTimestampMs,
  parseToolOutput,
  pickTitleField,
  statusLabel,
  statusTone,
  editErrorMessage,
  harnessErrorMessage,
  toolErrorMessage,
} from "./toolValue";

describe("humanizeKey", () => {
  it.each([
    ["todoList", "Todo list"],
    ["next_run_at", "Next run at"],
    ["includeComments", "Include comments"],
    ["HTTPStatus", "HTTP status"],
    ["pr_ids", "PR IDs"],
    ["dry-run", "Dry run"],
  ])("%s -> %s", (key, label) => {
    expect(humanizeKey(key)).toBe(label);
  });

  it("keeps a key that has no word characters", () => {
    expect(humanizeKey("__")).toBe("__");
  });

  it("treats inherited object names as plain words", () => {
    // WHY: payload keys are arbitrary JSON; `constructor` must not hit Object.prototype.
    expect(humanizeKey("constructor")).toBe("Constructor");
    expect(humanizeKey("toString")).toBe("To string");
  });
});

describe("parseToolOutput", () => {
  it("reads JSON objects and arrays as JSON, anything else as text", () => {
    expect(parseToolOutput('{"a": 1}')).toEqual({
      kind: "json",
      value: { a: 1 },
      text: '{"a": 1}',
    });
    expect(parseToolOutput("[1, 2]")).toMatchObject({ kind: "json", value: [1, 2] });
    expect(parseToolOutput("42")).toEqual({ kind: "text", text: "42" });
    expect(parseToolOutput("{not json")).toEqual({ kind: "text", text: "{not json" });
  });

  it("unwraps an MCP content-block result to the JSON its text carries", () => {
    // WHY: Claude-native stores MCP results as content blocks, so the server's
    // JSON arrives as an escaped string inside `text`.
    const output = JSON.stringify([{ type: "text", text: '{"id": "OMNI-1", "state": "Done"}' }]);
    expect(parseToolOutput(output)).toEqual({
      kind: "json",
      value: { id: "OMNI-1", state: "Done" },
      text: '{"id": "OMNI-1", "state": "Done"}',
    });
  });

  it("unwraps text content blocks that are not JSON to plain text", () => {
    const output = JSON.stringify([
      { type: "text", text: "First part." },
      { type: "image", data: "..." },
      { type: "text", text: "Second part." },
    ]);
    expect(parseToolOutput(output)).toEqual({ kind: "text", text: "First part.\n\nSecond part." });
  });

  it("unwraps Omnigent's result wrapper around a harness's non-JSON output", () => {
    // WHY: a dispatched claude-sdk MCP failure is stored as `{"result": "Error: ..."}`.
    expect(parseToolOutput('{"result": "Error: 422 Validation Failed"}')).toEqual({
      kind: "text",
      text: "Error: 422 Validation Failed",
    });
    expect(parseToolOutput(JSON.stringify({ result: '{"id": "OMNI-1"}' }))).toMatchObject({
      kind: "json",
      value: { id: "OMNI-1" },
    });
    // A policy verdict carries more than the result, so it stays a record.
    expect(parseToolOutput('{"result": "DENY", "reason": "Blocked."}')).toMatchObject({
      kind: "json",
    });
  });

  it("keeps an array without text blocks as JSON", () => {
    const output = JSON.stringify([{ type: "tool_reference", tool_name: "sys_os_read" }]);
    expect(parseToolOutput(output)).toMatchObject({ kind: "json" });
  });
});

describe("toolErrorMessage", () => {
  it.each([
    "Permission for this action was denied by the Claude Code auto mode classifier. Reason: The action needs approval.",
    "Permission for this action has been denied. Reason: The action needs approval.",
    "Permission for this tool use was denied. It requires approval, and this session has no approval surface",
    "Claude requested permissions to use Agent, but you haven't granted it yet.",
  ])("recognizes a native permission denial without an error prefix: %s", (output) => {
    expect(toolErrorMessage(parseToolOutput(output))).toBe(output);
    expect(toolErrorMessage(parseToolOutput(`The agent reported: ${output}`))).toBeNull();
  });
  it.each([
    ['{"error": "malformed arguments JSON"}', "malformed arguments JSON"],
    ['{"error": {"code": 404, "message": "Not found"}}', "Not found"],
    ["Error: 422 Validation Failed", "Error: 422 Validation Failed"],
    ["MCP error -32602: Invalid arguments", "MCP error -32602: Invalid arguments"],
    ["<tool_use_error>File does not exist.</tool_use_error>", "File does not exist."],
    ['{"error": true, "message": "Rate limited"}', "Rate limited"],
    ['{"error": true}', "The tool reported an error."],
    ['{"error": {"code": 500}}', "The tool reported an error."],
    ["<tool_use_error></tool_use_error>", "The tool reported an error."],
    [
      '{"content": [{"type": "text", "text": "Could not find the text in a.py."}], "details": {}, "isError": true}',
      "Could not find the text in a.py.",
    ],
    ['{"content": [], "isError": true}', "The tool reported an error."],
  ])("reports %s as a failure", (output, message) => {
    expect(toolErrorMessage(parseToolOutput(output))).toBe(message);
  });

  it.each([
    "Error handling in the parser works as expected.",
    '{"errors": []}',
    '{"error": null}',
    '{"content": [{"type": "text", "text": "Done."}], "isError": false}',
    "Task plan updated (2 tasks).",
  ])("treats %s as a success", (output) => {
    expect(toolErrorMessage(parseToolOutput(output))).toBeNull();
  });
});

describe("contentEnvelopeText", () => {
  it("joins the text blocks of a content envelope", () => {
    const value = {
      content: [
        { type: "text", text: "Successfully replaced text in a.py." },
        { type: "text", text: "Lines 3-4 changed." },
      ],
      details: { diff: "+x" },
    };
    expect(contentEnvelopeText(value)).toBe(
      "Successfully replaced text in a.py.\n\nLines 3-4 changed.",
    );
  });

  it.each([
    [{ content: [{ type: "text", text: "Failed." }], isError: true }],
    [{ content: "Done." }],
    [[{ type: "text", text: "Done." }]],
  ])("returns null for %j", (value) => {
    expect(contentEnvelopeText(value)).toBeNull();
  });
});

describe("editErrorMessage", () => {
  it.each([
    ["[error] Error: oldString not found in content", "Error: oldString not found in content"],
    ["[error]", "The tool reported an error."],
    [
      "<tool_use_error>String to replace not found.</tool_use_error>",
      "String to replace not found.",
    ],
  ])("reports %s as a failure", (output, message) => {
    expect(editErrorMessage(output)).toBe(message);
  });

  it.each([
    "[errors] none",
    "[ERROR] plugin missing; continuing.",
    "Edit applied.",
    '{"content": [{"type": "text", "text": "Successfully replaced text in a.py."}]}',
  ])("treats %s as a success", (output) => {
    expect(editErrorMessage(output)).toBeNull();
  });

  it('matches "[error]" only on the edit path, not in toolErrorMessage', () => {
    const output = "[error] recovered cache entry";
    expect(editErrorMessage(output)).toBe("recovered cache entry");
    expect(toolErrorMessage(parseToolOutput(output))).toBeNull();
  });
});

describe("harnessErrorMessage", () => {
  const read = (output: string, bracketed: boolean) =>
    harnessErrorMessage(parseToolOutput(output), { bracketed });

  it.each([
    ["<tool_use_error>Permission denied</tool_use_error>", false, "Permission denied"],
    ["\u001b[31m<tool_use_error>Denied", false, "Denied"],
    ["[error] Permission denied", true, "Permission denied"],
    ["[error]", true, "The tool reported an error."],
    ["Permission for this tool use was denied.", false, "Permission for this tool use was denied."],
    ["Permission to use Bash has been denied.", false, "Permission to use Bash has been denied."],
    [
      "Permission to use Bash with command ls has been denied.",
      false,
      "Permission to use Bash with command ls has been denied.",
    ],
    [
      "Permission for this action was denied by the Claude Code auto mode classifier. Reason: X.",
      false,
      "Permission for this action was denied by the Claude Code auto mode classifier. Reason: X.",
    ],
    [
      "Permission for this action has been denied. Reason: Approval is required.",
      false,
      "Permission for this action has been denied. Reason: Approval is required.",
    ],
    [
      "Claude requested permissions to use Bash, but you haven't granted it yet.",
      false,
      "Claude requested permissions to use Bash, but you haven't granted it yet.",
    ],
    // claude-sdk's own refusals, from `ClaudeSDKExecutor`'s permission gate.
    ["Denied via Omnigent elicitation", false, "Denied via Omnigent elicitation"],
    ["Denied by Omnigent TOOL_CALL policy", false, "Denied by Omnigent TOOL_CALL policy"],
    [
      "Approval required by Omnigent TOOL_CALL policy",
      false,
      "Approval required by Omnigent TOOL_CALL policy",
    ],
    [
      "Unexpected Omnigent TOOL_CALL policy verdict: 'BOGUS'",
      false,
      "Unexpected Omnigent TOOL_CALL policy verdict: 'BOGUS'",
    ],
    [
      "Permission to use Bash has been auto-denied (prompts unavailable).",
      false,
      "Permission to use Bash has been auto-denied (prompts unavailable).",
    ],
    [
      "The user doesn't want to take this action right now. STOP what you are doing.",
      false,
      "The user doesn't want to take this action right now.",
    ],
    [
      "The user doesn't want to proceed with this tool use. The tool use was rejected.",
      false,
      "The user doesn't want to proceed with this tool use.",
    ],
  ])("reports %j as a failure", (output, bracketed, message) => {
    expect(read(output, bracketed)).toBe(message);
  });

  it.each([
    ["[error] printed by the command", false],
    ["Error: printed by the command", true],
    ["[ERROR] build log", true],
    ['{"error": "a JSON field"}', true],
    ["Denied via Omnigent elicitation, then retried", false],
  ])("treats %j as output", (output, bracketed) => {
    expect(read(output, bracketed)).toBeNull();
  });
});

describe("pickTitleField", () => {
  it("skips a multi-line body in favor of a single-line title", () => {
    expect(pickTitleField({ content: "line one\nline two", name: "notes.md" })).toEqual({
      key: "name",
      value: "notes.md",
    });
    expect(pickTitleField({ id: 1 })).toBeNull();
  });
});

describe("statusTone", () => {
  it.each([
    ["completed", "success"],
    ["In_Progress", "active"],
    ["FAILED", "failure"],
    ["not-started", "neutral"],
    ["constructor", "neutral"],
  ])("%s -> %s", (status, tone) => {
    expect(statusTone(status)).toBe(tone);
  });

  it("labels a status as words", () => {
    expect(statusLabel("in_progress")).toBe("in progress");
  });
});

describe("isoTimestampMs", () => {
  it("parses ISO date-times only", () => {
    expect(isoTimestampMs("2026-10-27T09:00:00-07:00")).toBe(Date.parse("2026-10-27T16:00:00Z"));
    expect(isoTimestampMs("2026-10-24T18:02:11.123Z")).not.toBeNull();
    expect(isoTimestampMs("2026-10-27")).toBeNull();
    // Date.parse would roll these into the next month.
    expect(isoTimestampMs("2026-02-30T10:00:00Z")).toBeNull();
    expect(isoTimestampMs("2026-13-01T10:00:00Z")).toBeNull();
    expect(isoTimestampMs("tomorrow at 9")).toBeNull();
  });
});

describe("isProseText", () => {
  it("renders text under a prose field name as markdown", () => {
    for (const key of ["description", "pr_body", "comments", "releaseNote", "summary"]) {
      expect(isProseText("## Summary\n\n- Fix it", key)).toBe(true);
    }
    expect(isProseText("[1] See the RFC.\n\nMore notes", "summary")).toBe(true);
  });

  it("keeps text under any other field name literal", () => {
    // WHY: markdown-looking text is often code or output; only a prose field name marks prose.
    const markdown = "## Setup\n\n- Run **the app**\n";
    expect(isProseText(markdown)).toBe(false);
    for (const key of ["text", "prompt", "message", "content", "oldText", "output", "body_html"]) {
      expect(isProseText(markdown, key)).toBe(false);
    }
  });

  it("keeps data under a prose field name literal", () => {
    for (const data of [
      '{\n  "error": "bad"\n}',
      "[\n  true,\n  false\n]",
      '<?xml version="1.0"?>\n<a/>',
      "<!DOCTYPE html>\n<p>Hi</p>",
    ]) {
      expect(isProseText(data, "body")).toBe(false);
    }
  });
});
