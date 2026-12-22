import { describe, expect, it } from "vitest";
import type { MessageContentBlock } from "@/lib/blocks";
import {
  claudeTaskNotificationMarker,
  taskNotificationMarkerContent,
  isClaudeAgentMessageContent,
  isClaudeInjectedContextContent,
  isSystemUserContent,
  parseSystemMessage,
  stripAutomationContext,
  unwrapClaudePastedContent,
  AUTOMATION_CONTEXT_NOTE,
  EARLIER_AUTOMATION_CONTEXT_NOTES,
} from "./systemMessage";

describe("isClaudeAgentMessageContent", () => {
  const message =
    '<teammate-message teammate_id="researcher" color="blue">Report</teammate-message>';
  const handback = '<agent-message from="researcher">Report</agent-message>';
  const text = (s: string): MessageContentBlock[] => [{ type: "input_text", text: s }];
  const result =
    "<task-notification><task-id>agent-1</task-id><result>Report</result></task-notification>";

  it.each([
    message,
    handback,
    result,
    ` \n${message}\n${message}\n`,
    `${message}\n${handback}`,
    `<teammate-message teammate_id="researcher">{"type":"idle_notification"}</teammate-message>`,
    `Another Claude session sent a message:\n${message}`,
    `Another Claude session sent a message:\n${handback}`,
    `Another Claude session sent a message while you were working:\n${message}`,
    `A peer session sent a message while you were working:\n${message}`,
    `Another Claude session sent a message:\n${message}\n\nThis came from another Claude session — not typed by your user, but very likely working on their behalf.`,
    `Another Claude session sent a message:\n${message}\n\nThat "other Claude session" is an agent working inside this same session — a subagent or teammate spawned on your user's behalf.`,
    "<task-notification><task-id>task-1</task-id><summary>Agent reviewer finished</summary></task-notification>",
  ])("recognizes native task/team context: %s", (value) => {
    expect(isClaudeAgentMessageContent(text(value))).toBe(true);
  });

  it.each([
    "hello",
    `Can you explain ${message}?`,
    `\`\`\`xml\n${message}\n\`\`\``,
    `> ${message}`,
    `${message}\nWhat does this message mean?`,
    `${handback}\nWhat does this message mean?`,
    `\`\`\`xml\n${handback}\n\`\`\``,
    `Another Claude session sent a message:\n${message}\nWhat does this message mean?`,
    '<teammate-message teammate_id="researcher">incomplete',
    "<teammate-message>missing sender</teammate-message>",
    "<agent-message>missing sender</agent-message>",
    '<agent-message from="researcher">incomplete',
    "<task-notification>missing task id</task-notification>",
    "<task-notification><task-id>task-1</task-id><summary>Background command completed</summary></task-notification>",
    "<task-notification><task-id>task-1</task-id><summary>Monitor event</summary></task-notification>",
    `${result}\nWhat does this mean?`,
    `\`\`\`xml\n${result}\n\`\`\``,
  ])("keeps human discussion and incomplete envelopes visible: %s", (value) => {
    expect(isClaudeAgentMessageContent(text(value))).toBe(false);
  });

  it("does not hide a message containing real user text or attachments", () => {
    expect(isClaudeAgentMessageContent([...text(message), ...text("Please explain this.")])).toBe(
      false,
    );
    expect(
      isClaudeAgentMessageContent([...text(message), { type: "input_image", file_id: "f1" }]),
    ).toBe(false);
    expect(isClaudeAgentMessageContent([...text(result), ...text("Please explain this.")])).toBe(
      false,
    );
    expect(
      taskNotificationMarkerContent([...text(result), ...text("Please explain this.")]),
    ).toBeNull();
    expect(
      taskNotificationMarkerContent([...text(result), { type: "input_image", file_id: "f1" }]),
    ).toBeNull();
    expect(taskNotificationMarkerContent(text(result))).toBeNull();
    expect(isClaudeAgentMessageContent([])).toBe(false);
  });
});

describe("isClaudeInjectedContextContent", () => {
  const text = (s: string): MessageContentBlock[] => [{ type: "input_text", text: s }];
  const reminder = (body: string) => `<system-reminder>\n${body}\n</system-reminder>`;
  const instructions = reminder(
    "Codebase and user instructions are shown below. Be sure to adhere to these instructions. IMPORTANT: These instructions OVERRIDE any default behavior and you MUST follow them exactly as written.\n\n" +
      "Contents of /home/user/.claude/projects/-home-user/memory/MEMORY.md (user's auto-memory, persists across conversations):\n\n" +
      "# Memory index\n- [Example](example.md) — an example memory",
  );
  const sessionContext = reminder(
    "As you answer the user's questions, you can use the following context:\n# currentDate\nToday's date is 2026-12-21.\n\n      IMPORTANT: this context may or may not be relevant to your tasks.",
  );

  it.each([
    instructions,
    sessionContext,
    `\n${instructions}\n\n${sessionContext}\n`,
    `${reminder("The user opened example.ts in the IDE.")}\n${instructions}`,
    reminder(
      "These instruction files changed — each replaces its earlier copy:\n\nContents of CLAUDE.md:",
    ),
    reminder("The session context has changed; these values replace the earlier ones:"),
    reminder("Contents of /repo/.claude/rules/general.md:\n\n# Rules\nKeep changes focused."),
  ])("hides Claude Code's injected context: %s", (value) => {
    expect(isClaudeInjectedContextContent(text(value))).toBe(true);
    expect(isClaudeInjectedContextContent([...text(value), ...text(sessionContext)])).toBe(true);
  });

  it.each([
    reminder("The user opened example.ts in the IDE."),
    `${instructions}\nWhy does Claude see this reminder?`,
    `Explain this:\n${instructions}`,
    "<system-reminder>\nCodebase and user instructions are shown below.",
    reminder("Please read: Codebase and user instructions are shown below."),
    reminder("Contents of my notes:\nKeep changes focused."),
  ])("keeps other messages visible: %s", (value) => {
    expect(isClaudeInjectedContextContent(text(value))).toBe(false);
  });

  it("keeps typed text and attachments sent with the context visible", () => {
    expect(
      isClaudeInjectedContextContent([...text(instructions), ...text("Summarize this.")]),
    ).toBe(false);
    expect(
      isClaudeInjectedContextContent([
        ...text(instructions),
        { type: "input_image", file_id: "f1" },
      ]),
    ).toBe(false);
    expect(isClaudeInjectedContextContent([])).toBe(false);
  });
});

describe("unwrapClaudePastedContent", () => {
  it.each([
    ['<pasted_content id="7b3d">\nDaily briefing\n</pasted_content id="7b3d">\n', "Daily briefing"],
    ['\n<pasted_content id="ab12">\nline one\nline two\n</pasted_content>', "line one\nline two"],
    [
      'Compare <pasted_content id="a1">\nfirst\n</pasted_content id="a1"> with <pasted_content id="b2">\nsecond\n</pasted_content id="b2">',
      "Compare first with second",
    ],
  ])("unwraps %j", (raw, expected) => {
    expect(unwrapClaudePastedContent(raw)).toBe(expected);
  });

  it.each(["Explain the <pasted_content> tag.", '<pasted_content id="7b3d">\nunterminated'])(
    "leaves text without a complete wrapper unchanged: %j",
    (raw) => {
      expect(unwrapClaudePastedContent(raw)).toBe(raw);
    },
  );
});

describe("parseSystemMessage", () => {
  it("recognizes the automatic continuation notice", () => {
    expect(parseSystemMessage("[System: session resumed]\nContinue existing work.")).toEqual({
      kind: "session_resumed",
      label: "Session resumed",
      body: "Continue existing work.",
    });
  });

  it("returns null for plain user text", () => {
    expect(parseSystemMessage("hello world")).toBeNull();
    expect(parseSystemMessage("[note: not a system message]")).toBeNull();
  });

  it("parses sub-agent completion with body", () => {
    const r = parseSystemMessage("[System: task t_abc (sub_agent) completed]\nfinal answer here");
    expect(r).toEqual({
      kind: "task_completed",
      label: "Sub-agent t_abc completed",
      body: "final answer here",
    });
  });

  it("parses tool completion with multi-line body", () => {
    const r = parseSystemMessage("[System: task t_x (tool) completed]\nline one\nline two");
    expect(r).toEqual({
      kind: "task_completed",
      label: "Tool t_x completed",
      body: "line one\nline two",
    });
  });

  it("parses client_tool completion", () => {
    const r = parseSystemMessage("[System: task t_99 (client_tool) completed]\nresult");
    expect(r?.kind).toBe("task_completed");
    expect(r?.label).toBe("Client tool t_99 completed");
  });

  it("parses task failure with message + traceback", () => {
    const r = parseSystemMessage("[System: task t_abc (tool) failed]\nBoom\nTraceback ...");
    expect(r).toEqual({
      kind: "task_failed",
      label: "Tool t_abc failed",
      body: "Boom\nTraceback ...",
    });
  });

  it("parses task cancellation (no body)", () => {
    const r = parseSystemMessage("[System: task t_abc (sub_agent) cancelled]");
    expect(r).toEqual({
      kind: "task_cancelled",
      label: "Sub-agent t_abc cancelled",
      body: "",
    });
  });

  it("parses bare timer firing (no note)", () => {
    const r = parseSystemMessage("[System: timer my_timer fired]");
    expect(r).toEqual({
      kind: "timer_fired",
      label: "Timer my_timer fired",
      body: "",
    });
  });

  it("parses timer firing with note in body", () => {
    const r = parseSystemMessage("[System: timer my_timer fired]\nnote: 'check on the build'");
    expect(r).toEqual({
      kind: "timer_fired",
      label: "Timer my_timer fired",
      body: "note: 'check on the build'",
    });
  });

  it("parses terminal idle with id", () => {
    const r = parseSystemMessage("[System: terminal shell:session1 is idle]");
    expect(r).toEqual({
      kind: "terminal_idle",
      label: "Terminal shell:session1 idle",
      body: "",
    });
  });

  // Both runtime notice shapes must keep automatic wake rows hidden.
  it.each(["1 result", "results"])("classifies a %s wake as a sub-agent notice", (waiting) => {
    const r = parseSystemMessage(
      `[System: sub-agent claude_code/joke-programming finished (completed) — ${waiting} waiting in inbox. Call sys_read_inbox to collect.]`,
    );

    expect(r).toEqual({
      kind: "subagent_wake",
      label: "Sub-agent result ready",
      body: "",
    });
  });

  it("falls back to generic for known prefix but unknown pattern", () => {
    const r = parseSystemMessage("[System: something brand new]");
    expect(r).toEqual({
      kind: "generic",
      label: "something brand new",
      body: "",
    });
  });

  it.each(["[Request interrupted by user]", "[Request interrupted by user for tool use]"])(
    "classifies Claude's interrupt marker %s as a muted indicator",
    (text) => {
      // Claude Code's own Escape record, mirrored from its transcript. We keep
      // it in history but render it as "System: Interrupted", not a user bubble.
      const r = parseSystemMessage(text);
      expect(r).toEqual({ kind: "interrupted", label: "Interrupted", body: "" });
    },
  );

  it("classifies the runner's synthesized codex interrupt marker", () => {
    // codex-native writes no interrupt record, so the runner synthesizes
    // `[System: interrupted]`; it must render as the same "Interrupted" badge
    // as Claude's marker (consistent UX across native harnesses).
    const r = parseSystemMessage(
      "[System: interrupted]\nThe assistant response may be incomplete.",
    );
    expect(r).toEqual({
      kind: "interrupted",
      label: "Interrupted",
      body: "The assistant response may be incomplete.",
    });
  });

  it("does not misclassify a real user message mentioning interruption", () => {
    // Prefix-anchored: only the exact bracketed marker re-classifies, so a
    // user genuinely talking about interrupts still renders as their message.
    expect(parseSystemMessage("can you handle [Request interrupted by user]?")).toBeNull();
    expect(parseSystemMessage("[Request interrupted by user?]")).toBeNull();
  });

  it("parses a fired reminder with a title", () => {
    const r = parseSystemMessage(
      "[Reminder: Check CI on PR #123 — set for 2026-11-12 23:00 UTC]\nCheck whether CI passed.",
    );
    expect(r).toEqual({
      kind: "reminder",
      label: "Reminder",
      body: "Check whether CI passed.",
      reminderAt: Date.parse("2026-11-12T23:00:00Z") / 1000,
      reminderTitle: "Check CI on PR #123",
    });
  });

  it("parses a legacy untitled reminder header", () => {
    const r = parseSystemMessage(
      "[Reminder set for 2026-11-12 23:00 UTC]\nCheck whether CI passed.",
    );
    expect(r).toEqual({
      kind: "reminder",
      label: "Reminder",
      body: "Check whether CI passed.",
      reminderAt: Date.parse("2026-11-12T23:00:00Z") / 1000,
    });
  });

  it("keeps a reminder whose message spans many lines intact", () => {
    const r = parseSystemMessage(
      "[Reminder: Check CI — set for 2026-11-12 23:00 UTC]\nline one\nline two",
    );
    expect(r?.body).toBe("line one\nline two");
  });

  it("does not misclassify a user quoting or varying the reminder header", () => {
    expect(
      parseSystemMessage("what does [Reminder set for 2026-11-12 23:00 UTC] mean?"),
    ).toBeNull();
    expect(parseSystemMessage("[Reminder set for 2026-11-12 23:00:00 UTC]")).toBeNull();
    expect(parseSystemMessage("[Reminder: no time here]")).toBeNull();
    expect(parseSystemMessage("[Reminder set for 2026-11-12 23:00 PST]")).toBeNull();
  });
});

describe("isSystemUserContent", () => {
  const text = (s: string): MessageContentBlock[] => [{ type: "input_text", text: s }];

  it("flags a [System: …] marker as a system (non-turn) message", () => {
    expect(isSystemUserContent(text("[System: timer t1 fired]"))).toBe(true);
  });

  it("flags a fired reminder as a system (non-turn) message", () => {
    expect(
      isSystemUserContent(
        text("[Reminder: Check CI — set for 2026-11-12 23:00 UTC]\nCheck whether CI passed."),
      ),
    ).toBe(true);
  });

  it("treats a plain user message as a real turn", () => {
    expect(isSystemUserContent(text("what's the weather?"))).toBe(false);
  });

  it("still sees the marker after stripping an [Attached: …] prefix", () => {
    // The bubble render strips attachment markers before showing text, so the
    // predicate must too — otherwise the leading marker would hide the header.
    expect(isSystemUserContent(text("[Attached: foo.txt] [System: timer t1 fired]"))).toBe(true);
  });

  it("never treats a message with real attachments as a system marker", () => {
    // A genuine upload is always a real user turn, even if its text parses as
    // a marker — attachments can't ride along on a runtime notice.
    const withImage: MessageContentBlock[] = [
      { type: "input_text", text: "[System: timer t1 fired]" },
      { type: "input_image", file_id: "f1" },
    ];
    expect(isSystemUserContent(withImage)).toBe(false);
  });
});

describe("Claude background-task notifications", () => {
  const notification = [
    "<task-notification>",
    "<task-id>b3f9a2c1d</task-id>",
    "<tool-use-id>toolu_bdrk_01Xy7Q2PfLm8RkVn3Ws4Tz9A</tool-use-id>",
    "<output-file>/tmp/claude/tasks/b3f9a2c1d.output</output-file>",
    "<status>completed</status>",
    '<summary>Background command "air run" completed (exit code 0)</summary>',
    "</task-notification>",
  ].join("\n");

  it("re-labels a notification as a marker whose header parses as a completed task", () => {
    const marker = claudeTaskNotificationMarker(notification);
    expect(marker).toBe(
      "[System: background task b3f9a2c1d completed]\n" +
        'Background command "air run" completed (exit code 0)',
    );
    expect(parseSystemMessage(marker!)).toEqual({
      kind: "task_completed",
      label: "Background task completed",
      body: 'Background command "air run" completed (exit code 0)',
    });
    // Marker content is a system row, not a human turn.
    expect(isSystemUserContent([{ type: "input_text", text: marker! }])).toBe(true);
  });

  it("maps failed and unknown statuses to the matching marker kinds", () => {
    expect(
      parseSystemMessage(
        claudeTaskNotificationMarker(
          "<task-notification>\n<task-id>t1</task-id>\n<status>failed</status>\n</task-notification>",
        )!,
      ),
    ).toEqual({ kind: "task_failed", label: "Background task failed", body: "" });
    expect(
      parseSystemMessage(
        claudeTaskNotificationMarker(
          "<task-notification>\n<task-id>t2</task-id>\n<summary>Monitor event</summary>\n</task-notification>",
        )!,
      ),
    ).toEqual({ kind: "generic", label: "Background task finished", body: "Monitor event" });
  });

  it("falls back to an 'unknown' id when the task-id is empty or contains whitespace", () => {
    for (const id of ["", "  ", "two words", "a\nb"]) {
      const marker = claudeTaskNotificationMarker(
        `<task-notification>\n<task-id>${id}</task-id>\n<status>completed</status>\n</task-notification>`,
      );
      expect(marker).toBe("[System: background task unknown completed]");
      expect(parseSystemMessage(marker!)?.kind).toBe("task_completed");
    }
  });

  it("leaves ordinary user text and partial markup alone", () => {
    expect(claudeTaskNotificationMarker("please run the tests")).toBeNull();
    expect(claudeTaskNotificationMarker("<task-notification> unterminated")).toBeNull();
    expect(taskNotificationMarkerContent([{ type: "input_text", text: "hi" }])).toBeNull();
    expect(taskNotificationMarkerContent([{ type: "input_text", text: notification }])).toEqual([
      {
        type: "input_text",
        text:
          "[System: background task b3f9a2c1d completed]\n" +
          'Background command "air run" completed (exit code 0)',
      },
    ]);
  });
});

describe("stripAutomationContext", () => {
  it("preserves ordinary and incomplete messages", () => {
    for (const text of [
      "Note: an Omnigent automation sent this message, and no one is watching.",
      "Explain <omnigent-automation-context> in this example.",
      "Review this example:\n\n<omnigent-automation-context>\nNote: an Omnigent automation sent this message, example.</omnigent-automation-context>\nPlease explain the example.\n</omnigent-automation-context>",
      "Summarize today.\n\n<omnigent-automation-context>\nNote: an Omnigent automation sent this message, include a table.\n</omnigent-automation-context>",
      `Summarize today.\n\n${AUTOMATION_CONTEXT_NOTE.replace("no one is watching this run.", "include a table.")}`,
      `Summarize today.\n\n${AUTOMATION_CONTEXT_NOTE}\nExplain the note.`,
      "Task\n\n<omnigent-automation-context>\nNote: an Omnigent automation sent this message,",
      "Task\n\n<omnigent-automation-context>\nUser text\n</omnigent-automation-context>",
      "Review this example:\n\n<omnigent-automation-context>\nNote: an Omnigent automation sent this message,\n</omnigent-automation-context>\nACTUAL USER TASK: explain the example and the extra closing tag.\n</omnigent-automation-context>",
    ])
      expect(stripAutomationContext(text)).toBe(text);
  });

  it.each(["", "\n  "])(
    "strips a complete trailing note with trailing whitespace %j",
    (trailing) => {
      expect(
        stripAutomationContext(`Review the changes.\n\n${AUTOMATION_CONTEXT_NOTE}${trailing}`),
      ).toBe("Review the changes.");
    },
  );

  it.each(["Run time", "Scheduled occurrence time"])(
    "strips the canonical note with %s",
    (label) => {
      const timed = (line: string) =>
        `Review the changes.\n\n${AUTOMATION_CONTEXT_NOTE.replace(
          "<omnigent-automation-context>\n",
          `<omnigent-automation-context>\n${line}\n`,
        )}`;
      expect(
        stripAutomationContext(timed(`${label}: 2026-11-17T06:03:34Z (Unix time 1794895414).`)),
      ).toBe("Review the changes.");
      for (const line of [
        `${label}: soon.`,
        `${label}: 2026-11-17T06:03:34Z (Unix time 1794895414). Also`,
      ]) {
        expect(stripAutomationContext(timed(line))).toBe(timed(line));
      }
    },
  );

  it("strips the note an earlier server sent", () => {
    for (const note of EARLIER_AUTOMATION_CONTEXT_NOTES) {
      expect(stripAutomationContext(`Review the changes.\n\n${note}`)).toBe("Review the changes.");
    }
  });
});
