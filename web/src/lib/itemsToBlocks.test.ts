// Vitest cases for the items → flat blocks translator. Hand-build item
// arrays matching the server's `ConversationItem` shape; assert on the
// resulting `AnyBlock[]`.

import { describe, expect, it, vi } from "vitest";
import { castAskUserQuestionPayload, exitPlanModePlan } from "./askUserQuestion";
import type {
  CompactionBlock,
  ElicitationBlock,
  ErrorBlock,
  NativeToolBlock,
  ReasoningBlock,
  SlashCommandBlock,
  TextDone,
  ToolGroup,
  ToolResultBlock,
  UserMessageBlock,
} from "./blocks";
import type { ConversationItem, ErrorItem } from "./conversationItems";
import { itemsToBlocks } from "./itemsToBlocks";

function userMessage(responseId: string, text: string, id = "msg_user"): ConversationItem {
  return {
    id,
    response_id: responseId,
    type: "message",
    role: "user",
    status: "completed",
    content: [{ type: "input_text", text }],
  };
}

function assistantMessage(
  responseId: string,
  text: string,
  id = "msg_asst",
  model = "test-agent",
): ConversationItem {
  return {
    id,
    response_id: responseId,
    type: "message",
    role: "assistant",
    status: "completed",
    model,
    content: [{ type: "output_text", text }],
  };
}

function functionCall(
  responseId: string,
  callId: string,
  name: string,
  args: Record<string, unknown>,
  id = `fc_${callId}`,
  model?: string,
): ConversationItem {
  return {
    id,
    response_id: responseId,
    type: "function_call",
    status: "completed",
    name,
    arguments: JSON.stringify(args),
    call_id: callId,
    ...(model === undefined ? {} : { model }),
  };
}

function functionCallOutput(
  responseId: string,
  callId: string,
  output: string,
  id = `fco_${callId}`,
): ConversationItem {
  return {
    id,
    response_id: responseId,
    type: "function_call_output",
    status: "completed",
    call_id: callId,
    output,
  };
}

describe("itemsToBlocks — flat shape", () => {
  it("skips meta messages so hidden skill context is not rendered on reload", () => {
    const items: ConversationItem[] = [
      {
        id: "msg_meta",
        response_id: "resp_skill",
        type: "message",
        status: "completed",
        role: "user",
        is_meta: true,
        content: [{ type: "input_text", text: "<skill>hidden</skill>" }],
      },
      userMessage("resp_1", "visible"),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks).toHaveLength(1);
    expect(blocks[0]!.type).toBe("user_message");
    expect((blocks[0] as UserMessageBlock).content).toEqual([
      { type: "input_text", text: "visible" },
    ]);
  });

  it("hides a Claude subagent task notification between real messages", () => {
    const items: ConversationItem[] = [
      userMessage("resp_before", "visible before", "msg_before"),
      userMessage(
        "resp_task",
        [
          "<task-notification>",
          "<task-id>a815d170defd74675</task-id>",
          "<tool-use-id>toolu_bdrk_01Uz3yFPSUrsqovLfRN4uhyt</tool-use-id>",
          "<output-file>/tmp/tasks/a815d170defd74675.output</output-file>",
          "<status>completed</status>",
          '<summary>Agent "Explore spec" finished</summary>',
          "<result>final report</result>",
          "</task-notification>",
        ].join("\n"),
        "msg_legacy_task_notification",
      ),
      userMessage("resp_after", "visible after", "msg_after"),
    ];

    const blocks = itemsToBlocks(items);

    const userBlocks = blocks.filter((b): b is UserMessageBlock => b.type === "user_message");
    const texts = userBlocks.map((b) => b.content.map((c) => ("text" in c ? c.text : "")).join(""));
    expect(texts).toEqual(["visible before", "visible after"]);
  });

  it("re-labels an is_meta task notification (bridge-marked) as a system marker", () => {
    const items: ConversationItem[] = [
      {
        id: "msg_wake",
        response_id: "resp_wake",
        type: "message",
        status: "completed",
        role: "user",
        is_meta: true,
        content: [
          {
            type: "input_text",
            text: [
              "<task-notification>",
              "<task-id>b3f9a2c1d</task-id>",
              "<status>failed</status>",
              "<summary>Background command exited 1</summary>",
              "</task-notification>",
            ].join("\n"),
          },
        ],
      },
    ];

    const blocks = itemsToBlocks(items);

    expect(blocks).toHaveLength(1);
    expect(blocks[0]!.type).toBe("user_message");
    expect((blocks[0] as UserMessageBlock).content).toEqual([
      {
        type: "input_text",
        text: "[System: background task b3f9a2c1d failed]\nBackground command exited 1",
      },
    ]);
  });

  it("re-labels a Claude Monitor task notification with optional fields omitted", () => {
    const items: ConversationItem[] = [
      userMessage(
        "resp_task",
        [
          "<task-notification>",
          "<task-id>b1mhekpmy</task-id>",
          '<summary>Monitor event: "PR 2086 E2E UI + npm test CI results"</summary>',
          "<event>E2E UI Tests (shard 2/3)\tfail\t1m50s\thttps://example.test</event>",
          "</task-notification>",
        ].join("\n"),
        "msg_legacy_monitor_notification",
      ),
    ];

    const blocks = itemsToBlocks(items);

    expect(blocks).toHaveLength(1);
    expect((blocks[0] as UserMessageBlock).content).toEqual([
      {
        type: "input_text",
        text:
          "[System: background task b1mhekpmy finished]\n" +
          'Monitor event: "PR 2086 E2E UI + npm test CI results"',
      },
    ]);
  });

  it.each([
    '<teammate-message teammate_id="reviewer">Review this</teammate-message>',
    '<agent-message from="reviewer">Review this</agent-message>',
  ])("preserves a human's bare envelope after reload: %s", (text) => {
    for (const authorship of [{ created_by: "alice@example.com" }, { user_authored: true }]) {
      const item = { ...userMessage("resp_user", text), ...authorship };
      expect(itemsToBlocks([item])).toMatchObject([
        { type: "user_message", content: [{ type: "input_text", text }] },
      ]);
      expect(itemsToBlocks([{ ...item, is_meta: true }])).toEqual([]);
    }
  });

  it("hides Claude's injected instructions stored as a mirrored terminal row", () => {
    const injected =
      "<system-reminder>\nCodebase and user instructions are shown below. Be sure to adhere to these instructions.\n\n" +
      "Contents of /home/user/.claude/projects/-home-user/memory/MEMORY.md (user's auto-memory, persists across conversations):\n\n" +
      "# Memory index\n</system-reminder>";
    const question = `${injected}\nWhy is this reminder here?`;
    for (const authorship of [{}, { created_by: "alice@example.com" }]) {
      const blocks = itemsToBlocks([
        { ...userMessage("resp_1", "Daily briefing", "msg_prompt"), ...authorship },
        { ...userMessage("resp_1", injected, "msg_context"), ...authorship },
        { ...userMessage("resp_2", question, "msg_question"), ...authorship },
      ]);
      expect(blocks.map((block) => block.ctx.itemId)).toEqual(["msg_prompt", "msg_question"]);
    }
    const typed = { ...userMessage("resp_3", injected, "msg_typed"), user_authored: true };
    expect(itemsToBlocks([typed])).toMatchObject([
      { type: "user_message", ctx: { itemId: "msg_typed" } },
    ]);
  });

  it("carries a message's origin onto its block, so a /loop run can be labelled", () => {
    const typed = { ...userMessage("resp_user", "check CI"), user_authored: true };
    expect(itemsToBlocks([{ ...typed, origin: "loop" }])).toMatchObject([
      { type: "user_message", origin: "loop" },
    ]);
    expect(itemsToBlocks([typed])[0]).not.toHaveProperty("origin");
  });

  it("keeps legacy teammate handbacks out of the transcript while preserving user discussion", () => {
    const envelope =
      '<teammate-message teammate_id="reviewer" summary="Review complete">Ready</teammate-message>';
    const blocks = itemsToBlocks([
      userMessage("resp_1", "Review this change", "msg_before"),
      userMessage("resp_2", envelope, "msg_teammate"),
      userMessage("resp_2", '<agent-message from="reviewer">Ready</agent-message>', "msg_report"),
      userMessage("resp_3", `Another Claude session sent a message:\n${envelope}`, "msg_peer"),
      assistantMessage("resp_3", "The review is complete."),
      userMessage("resp_4", `What does ${envelope} mean?`, "msg_after"),
    ]);

    expect(blocks.map((block) => block.ctx.itemId)).toEqual([
      "msg_before",
      "msg_asst",
      "msg_after",
    ]);
  });

  it("user + assistant items produce [UserMessageBlock, TextDone] in order", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Hello", "msg_user1"),
      assistantMessage("resp_1", "Hi there!", "msg_asst1"),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.length).toBe(2);
    expect(blocks[0]!.type).toBe("user_message");
    expect(blocks[1]!.type).toBe("text_done");

    const user = blocks[0] as UserMessageBlock;
    expect(user.ctx.itemId).toBe("msg_user1");
    expect(user.ctx.responseId).toBe("resp_1");
    expect(user.content).toEqual([{ type: "input_text", text: "Hello" }]);

    const asst = blocks[1] as TextDone;
    expect(asst.ctx.itemId).toBe("msg_asst1");
    expect(asst.ctx.responseId).toBe("resp_1");
    expect(asst.fullText).toBe("Hi there!");
  });

  it("text containing code fences → hasCodeBlocks=true", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Show me code"),
      assistantMessage("resp_1", "Here:\n```ts\nconst x = 1;\n```"),
    ];
    const blocks = itemsToBlocks(items);
    const td = blocks.find((b): b is TextDone => b.type === "text_done");
    expect(td?.hasCodeBlocks).toBe(true);
  });

  it("reasoning items survive history hydration", () => {
    const items: ConversationItem[] = [
      {
        id: "rs_1",
        response_id: "resp_1",
        type: "reasoning",
        status: "completed",
        model: "Pi",
        summary: [],
        content: [{ type: "reasoning_text", text: "Inspect the shared path first." }],
      },
      assistantMessage("resp_1", "Done."),
    ];
    const blocks = itemsToBlocks(items);
    const reasoning = blocks[0] as ReasoningBlock;
    expect(reasoning.type).toBe("reasoning_block");
    expect(reasoning.ctx.itemId).toBe("rs_1");
    expect(reasoning.ctx.responseId).toBe("resp_1");
    expect(reasoning.reasoningText).toBe("Inspect the shared path first.");
  });

  it("assistant interrupted marker is preserved on TextDone", () => {
    const items: ConversationItem[] = [
      {
        id: "msg_interrupted",
        response_id: "codex_turn_123",
        type: "message",
        role: "assistant",
        status: "completed",
        model: "codex-native-ui",
        interrupted: true,
        content: [{ type: "output_text", text: "partial answer" }],
      },
    ];
    const blocks = itemsToBlocks(items);
    const td = blocks.find((b): b is TextDone => b.type === "text_done");
    expect(td?.ctx.itemId).toBe("msg_interrupted");
    expect(td?.fullText).toBe("partial answer");
    expect(td?.interrupted).toBe(true);
  });

  it.each([
    ["commentary", "commentary"],
    ["summary", undefined],
  ] as const)("assistant phase %s reaches TextDone as %s", (stored, expected) => {
    // The server stores phases this client may not know yet; only known ones apply.
    const items: ConversationItem[] = [
      {
        id: "msg_commentary",
        response_id: "codex_turn_123",
        type: "message",
        role: "assistant",
        status: "completed",
        model: "codex-native-ui",
        phase: stored,
        content: [{ type: "output_text", text: "Checking the tests." }],
      },
    ];
    const td = itemsToBlocks(items).find((b): b is TextDone => b.type === "text_done");
    expect(td?.phase).toBe(expected);
  });

  it("error items carry an info level through to the block only when set", () => {
    const base = {
      response_id: "resp_notice",
      type: "error" as const,
      status: "completed" as const,
      source: "harness",
      code: "codex_thread_reset",
      message: "Codex started a fresh thread.",
    };
    const items: ConversationItem[] = [
      { ...base, id: "err_info", level: "info" },
      { ...base, id: "err_plain" },
    ];
    const [info, plain] = itemsToBlocks(items) as ErrorBlock[];
    expect(info?.level).toBe("info");
    expect(plain).not.toHaveProperty("level");
  });

  it("error items produce ErrorBlock banners on reload", () => {
    const items: ConversationItem[] = [
      {
        id: "err_1",
        response_id: "resp_failed",
        type: "error",
        status: "completed",
        source: "execution",
        code: "native_terminal_start_failed",
        message: "Native Codex requires the 'codex' CLI on PATH.",
      },
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.length).toBe(1);
    const error = blocks[0] as ErrorBlock;
    expect(error.type).toBe("error");
    expect(error.ctx.itemId).toBe("err_1");
    expect(error.ctx.responseId).toBe("resp_failed");
    expect(error.source).toBe("execution");
    expect(error.code).toBe("native_terminal_start_failed");
    expect(error.message).toBe("Native Codex requires the 'codex' CLI on PATH.");
  });

  it("error items keep their title and remediation on reload", () => {
    // The card's headline and sign-in link come from history after a reload,
    // not from the live stream, so the persisted item must carry them.
    const items: ConversationItem[] = [
      {
        id: "err_pending",
        response_id: "resp_pending",
        type: "error",
        status: "completed",
        source: "harness",
        code: "databricks_sign_in_pending",
        message: "Codex is waiting for a sign-in in this session's terminal.",
        title: "Codex can't start until you sign in to Databricks",
        remediation: "Open https://signin.example.com/device and enter code HQ7M-2KPD.",
      },
    ];
    const [error] = itemsToBlocks(items) as ErrorBlock[];
    expect(error?.title).toBe("Codex can't start until you sign in to Databricks");
    expect(error?.remediation).toContain("https://signin.example.com/device");
  });

  it("preserves input_image and input_file content on UserMessageBlock", () => {
    const items: ConversationItem[] = [
      {
        id: "msg_user_compound",
        response_id: "resp_1",
        type: "message",
        role: "user",
        status: "completed",
        content: [
          { type: "input_text", text: "Look at this " },
          { type: "input_image", file_id: "file_xyz" },
          { type: "input_text", text: "carefully." },
          { type: "input_file", file_id: "file_abc" },
        ],
      },
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.length).toBe(1);
    const user = blocks[0] as UserMessageBlock;
    expect(user.content).toEqual([
      { type: "input_text", text: "Look at this " },
      { type: "input_image", file_id: "file_xyz" },
      { type: "input_text", text: "carefully." },
      { type: "input_file", file_id: "file_abc" },
    ]);
  });
});

describe("itemsToBlocks — historical error attribution", () => {
  function errorItem(responseId: string, code = "RuntimeError"): ErrorItem {
    return {
      id: `err_${responseId}`,
      response_id: responseId,
      type: "error",
      status: "completed",
      source: "execution",
      code,
      message: "The turn did not complete.",
    };
  }

  it.each(["message", "function_call", "reasoning"] as const)(
    "attributes errors to the same response's %s agent after an agent switch",
    (type) => {
      function agentItem(responseId: string, model: string): ConversationItem {
        if (type === "message") {
          return assistantMessage(responseId, "Working on it.", `msg_${responseId}`, model);
        }
        if (type === "function_call") {
          return functionCall(responseId, responseId, "read_file", {}, `fc_${responseId}`, model);
        }
        return {
          id: `reasoning_${responseId}`,
          response_id: responseId,
          type: "reasoning",
          status: "completed",
          model,
          summary: [],
        };
      }

      const items = [
        agentItem("resp_polly", "polly"),
        errorItem("resp_polly"),
        agentItem("resp_claude", "claude-native-ui (switch ag_claude)"),
        errorItem("resp_claude", "native_turn_error"),
        errorItem("resp_no_output"),
      ];
      const errors = itemsToBlocks(items).filter((b): b is ErrorBlock => b.type === "error");

      expect(errors.map((error) => error.title)).toEqual([
        "Polly ran into an error during this turn.",
        "Claude Code ran into an error during this turn.",
        undefined,
      ]);
      expect(errors.map((error) => error.ctx.agent)).toEqual([null, null, null]);
      expect(errors.map((error) => error.ctx.responseId)).toEqual([
        "resp_polly",
        "resp_claude",
        "resp_no_output",
      ]);
    },
  );

  it.each([
    { ...userMessage("resp_failed", "Try again."), model: "polly" },
    {
      id: "routing",
      response_id: "resp_failed",
      type: "routing_decision",
      status: "completed",
      model: "provider-model",
      applied: true,
      rationale: "Selected for this task.",
    },
    {
      id: "compaction",
      response_id: "resp_failed",
      type: "compaction",
      status: "completed",
      model: "provider-model",
      summary: "Older context summarized.",
    },
  ] satisfies ConversationItem[])("does not infer an error's agent from $type", (item) => {
    const blocks = itemsToBlocks([
      assistantMessage("resp_earlier", "Earlier response", "msg_earlier", "claude-native-ui"),
      item,
      errorItem("resp_failed"),
    ]);
    expect(blocks.find((b): b is ErrorBlock => b.type === "error")?.title).toBeUndefined();
  });

  it("does not guess which of multiple response agents caused an error", () => {
    const blocks = itemsToBlocks([
      assistantMessage("resp_shared", "Parent response", "msg_parent", "polly"),
      assistantMessage("resp_shared", "Child response", "msg_child", "polly.worker"),
      errorItem("resp_shared"),
    ]);
    expect(blocks.find((b): b is ErrorBlock => b.type === "error")?.title).toBeUndefined();
  });

  it("preserves classified titles and informational notices with a known agent", () => {
    const blocks = itemsToBlocks([
      assistantMessage("resp_polly", "Working on it.", "msg_polly", "polly"),
      { ...errorItem("resp_polly"), id: "err_classified", title: "Specific diagnosis" },
      { ...errorItem("resp_polly"), id: "err_info", level: "info" },
    ]);
    const errors = blocks.filter((b): b is ErrorBlock => b.type === "error");
    expect(errors.map((error) => error.title)).toEqual(["Specific diagnosis", undefined]);
  });
});

describe("itemsToBlocks — tool calls", () => {
  it.each([
    ["Read", { file_path: "/notes.md" }, "Notes"],
    ["ExitPlanMode", { plan: "Update notes" }, "User has approved your plan."],
  ] as const)("parses the arguments of a persisted %s call only once", (name, args, output) => {
    const items = [
      functionCall("resp_1", "c1", name, args),
      functionCallOutput("resp_1", "c1", output),
    ];
    const parse = vi.spyOn(JSON, "parse");
    try {
      itemsToBlocks(items);
      const encoded = JSON.stringify(args);
      expect(parse.mock.calls.filter(([input]) => input === encoded)).toHaveLength(1);
    } finally {
      parse.mockRestore();
    }
  });

  it("function_call + function_call_output produce a ToolGroup paired with a ToolResultBlock by call_id", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "What's the time?"),
      functionCall("resp_1", "c1", "get_time", { tz: "UTC" }, "fc_c1"),
      functionCallOutput("resp_1", "c1", "12:00:00 UTC", "fco_c1"),
      assistantMessage("resp_1", "It's noon UTC."),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.map((b) => b.type)).toEqual([
      "user_message",
      "tool_group",
      "tool_result",
      "text_done",
    ]);
    const group = blocks[1] as ToolGroup;
    expect(group.ctx.itemId).toBe("fc_c1");
    expect(group.executions[0]!.callId).toBe("c1");
    expect(group.executions[0]!.arguments).toEqual({ tz: "UTC" });
    const result = blocks[2] as ToolResultBlock;
    expect(result.ctx.itemId).toBe("fco_c1");
    expect(result.callId).toBe("c1");
    expect(result.output).toBe("12:00:00 UTC");
  });

  it("multiple tool calls in one response_id stay flat (no bubble boundary)", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Read three files"),
      functionCall("resp_1", "c1", "Read", { file_path: "/a" }),
      functionCallOutput("resp_1", "c1", "A content"),
      functionCall("resp_1", "c2", "Read", { file_path: "/b" }),
      functionCallOutput("resp_1", "c2", "B content"),
      functionCall("resp_1", "c3", "Read", { file_path: "/c" }),
      functionCallOutput("resp_1", "c3", "C content"),
      assistantMessage("resp_1", "Done."),
    ];
    const blocks = itemsToBlocks(items);
    const groups = blocks.filter((b) => b.type === "tool_group");
    const results = blocks.filter((b) => b.type === "tool_result");
    expect(groups.length).toBe(3);
    expect(results.length).toBe(3);
    // All blocks share the response_id.
    for (const b of blocks) {
      expect(b.ctx.responseId).toBe("resp_1");
    }
  });

  it("malformed JSON arguments fall back to {} without crashing", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Call with bad args"),
      {
        id: "fc_bad",
        response_id: "resp_1",
        type: "function_call",
        status: "completed",
        name: "Bash",
        arguments: "not valid json",
        call_id: "c_bad",
      },
    ];
    const blocks = itemsToBlocks(items);
    const group = blocks.find((b): b is ToolGroup => b.type === "tool_group");
    expect(group?.executions[0]!.arguments).toEqual({});
  });
});

describe("itemsToBlocks — answered question and plan cards", () => {
  const QUESTIONS = {
    questions: [
      {
        question: "Which library should we use?",
        header: "Library",
        multiSelect: false,
        options: [{ label: "date-fns", description: "Small" }],
      },
      {
        question: 'Ship the "fast path" too?',
        header: "Scope",
        multiSelect: false,
        options: [{ label: "Yes", description: "Both" }],
      },
    ],
  };

  it("rebuilds the answered card ahead of the tool row it was gated on", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Pick for me"),
      functionCall("resp_1", "c1", "AskUserQuestion", QUESTIONS, "fc_c1", "claude-native-ui"),
      functionCallOutput(
        "resp_1",
        "c1",
        'Your questions have been answered: "Which library should we use?"="date-fns", ' +
          '"Ship the "fast path" too?"="Yes". You can now continue with these answers in mind.',
      ),
      assistantMessage("resp_1", "Using date-fns."),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.map((b) => b.type)).toEqual([
      "user_message",
      "elicitation",
      "tool_group",
      "tool_result",
      "text_done",
    ]);
    const card = blocks[1] as ElicitationBlock;
    expect(card.status).toBe("responded");
    expect(card.response).toEqual({
      action: "accept",
      content: {
        "Which library should we use?": "date-fns",
        'Ship the "fast path" too?': "Yes",
      },
    });
    // Keyed off the call's item id so re-hydration converges, and stamped
    // with the vendor so the card still reads "Claude Code".
    expect(card.ctx.itemId).toBe("fc_c1:answer");
    expect(card.policyName).toBe("claude_native_permission");
    expect(castAskUserQuestionPayload(card.askUserQuestion)?.questions).toHaveLength(2);
  });

  it("reads answers out of the free-text result shape too", () => {
    const items: ConversationItem[] = [
      functionCall("resp_1", "c1", "AskUserQuestion", QUESTIONS, "fc_c1"),
      functionCallOutput(
        "resp_1",
        "c1",
        'The user answered: "Which library should we use?"="whatever you think". Read the answers carefully.',
      ),
    ];
    const card = itemsToBlocks(items)[0] as ElicitationBlock;
    expect(card.response?.content).toEqual({
      "Which library should we use?": "whatever you think",
    });
  });

  it("keeps a tagged answer whole, including its session marker's quotes", () => {
    const tagged =
      'Base it on the fix from [Session: "Fix CI" id=s_ci subagent=no]\n\n' +
      "[Tagged sessions: read with sys_session_get_history]";
    const items: ConversationItem[] = [
      userMessage("resp_1", "Pick for me"),
      functionCall("resp_1", "c1", "AskUserQuestion", QUESTIONS, "fc_c1", "claude-native-ui"),
      functionCallOutput(
        "resp_1",
        "c1",
        `Your questions have been answered: "Which library should we use?"="${tagged}", ` +
          '"Ship the "fast path" too?"="Yes". You can now continue with these answers in mind.',
      ),
    ];
    const card = itemsToBlocks(items)[1] as ElicitationBlock;
    expect(card.response?.content).toEqual({
      "Which library should we use?": tagged,
      'Ship the "fast path" too?': "Yes",
    });
  });

  it("keeps an answer with several quotes, when it is the last one", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Pick for me"),
      functionCall("resp_1", "c1", "AskUserQuestion", QUESTIONS, "fc_c1", "claude-native-ui"),
      functionCallOutput(
        "resp_1",
        "c1",
        'Your questions have been answered: "Which library should we use?"="date-fns", ' +
          '"Ship the "fast path" too?"="Say "yes", then "ship" it". You can now continue.',
      ),
    ];
    const card = itemsToBlocks(items)[1] as ElicitationBlock;
    expect(card.response?.content).toEqual({
      "Which library should we use?": "date-fns",
      'Ship the "fast path" too?': 'Say "yes", then "ship" it',
    });
  });

  it("leaves an unanswered question as a plain tool row", () => {
    // No output yet (still parked, or the pair split across history pages):
    // the live snapshot owns the pending card, and a rebuilt one would have
    // to invent a verdict.
    const blocks = itemsToBlocks([
      functionCall("resp_1", "c1", "AskUserQuestion", QUESTIONS, "fc_c1"),
    ]);
    expect(blocks.map((b) => b.type)).toEqual(["tool_group"]);
  });

  it("leaves a dismissed question as a plain tool row", () => {
    const blocks = itemsToBlocks([
      functionCall("resp_1", "c1", "AskUserQuestion", QUESTIONS, "fc_c1"),
      functionCallOutput("resp_1", "c1", "The user doesn't want to proceed with this tool use."),
    ]);
    expect(blocks.map((b) => b.type)).toEqual(["tool_group", "tool_result"]);
  });

  it("rebuilds an approved plan card from the ExitPlanMode result", () => {
    const blocks = itemsToBlocks([
      functionCall("resp_1", "c1", "ExitPlanMode", { plan: "## Steps\n1. Do it" }, "fc_c1"),
      functionCallOutput("resp_1", "c1", "User has approved your plan. You can now start coding."),
    ]);
    const card = blocks[0] as ElicitationBlock;
    expect(card.type).toBe("elicitation");
    expect(card.response).toEqual({ action: "accept" });
    expect(exitPlanModePlan(card.exitPlanMode)).toBe("## Steps\n1. Do it");
  });

  it("keeps the tool row but skips the plan card when the arguments are malformed", () => {
    const blocks = itemsToBlocks([
      { ...functionCall("resp_1", "c1", "ExitPlanMode", {}), arguments: "{" },
      functionCallOutput("resp_1", "c1", "User has approved your plan."),
    ]);
    expect(blocks).toMatchObject([
      { type: "tool_group", executions: [{ arguments: {}, argsSummary: "" }] },
      { type: "tool_result", callId: "c1" },
    ]);
  });

  it("carries the feedback a rejected plan came back with", () => {
    const blocks = itemsToBlocks([
      functionCall("resp_1", "c1", "ExitPlanMode", { plan: "## Steps" }, "fc_c1"),
      functionCallOutput("resp_1", "c1", "Your time estimates are BS. Revise plan."),
    ]);
    const card = blocks[0] as ElicitationBlock;
    expect(card.response).toEqual({
      action: "decline",
      content: { feedback: "Your time estimates are BS. Revise plan." },
    });
  });
});

describe("itemsToBlocks — multiple responses", () => {
  it("items spanning two response_ids produce flat blocks with the right responseIds", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "First", "u1"),
      assistantMessage("resp_1", "Reply 1", "a1"),
      userMessage("resp_2", "Second", "u2"),
      assistantMessage("resp_2", "Reply 2", "a2"),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.length).toBe(4);
    expect(blocks[0]!.ctx.responseId).toBe("resp_1");
    expect(blocks[1]!.ctx.responseId).toBe("resp_1");
    expect(blocks[2]!.ctx.responseId).toBe("resp_2");
    expect(blocks[3]!.ctx.responseId).toBe("resp_2");
  });

  it("items without a response_id are silently skipped", () => {
    const items: ConversationItem[] = [
      {
        id: "x",
        response_id: "",
        type: "message",
        status: "completed",
      } as unknown as ConversationItem,
      userMessage("resp_1", "Hello"),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.length).toBe(1);
    expect(blocks[0]!.ctx.responseId).toBe("resp_1");
  });
});

describe("itemsToBlocks — native tools and compaction", () => {
  it("native tool item → NativeToolBlock with formatted label", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Search the web"),
      {
        id: "nt_1",
        response_id: "resp_1",
        type: "web_search_call",
        status: "completed",
        action: { type: "search", query: "omnigent framework" },
      },
      assistantMessage("resp_1", "Found relevant info."),
    ];
    const blocks = itemsToBlocks(items);
    const native = blocks.find((b): b is NativeToolBlock => b.type === "native_tool");
    expect(native).toBeDefined();
    expect(native!.toolType).toBe("web_search_call");
    expect(native!.label).toBe("web search: omnigent framework");
    expect(native!.ctx.itemId).toBe("nt_1");
  });

  it("slash_command item → SlashCommandBlock with name + arguments + output", () => {
    const items: ConversationItem[] = [
      {
        id: "sc_1",
        response_id: "resp_slash",
        type: "slash_command",
        status: "completed",
        kind: "skill",
        name: "oncall",
        arguments: "file-bug",
        output: "oncall: file-bug subcommand started",
        model: "claude-native-ui",
      },
    ];
    const blocks = itemsToBlocks(items);
    const slash = blocks.find((b): b is SlashCommandBlock => b.type === "slash_command");
    expect(slash).toBeDefined();
    expect(slash!.kind).toBe("skill");
    expect(slash!.name).toBe("oncall");
    expect(slash!.arguments).toBe("file-bug");
    expect(slash!.output).toBe("oncall: file-bug subcommand started");
    expect(slash!.ctx.itemId).toBe("sc_1");
    expect(slash!.ctx.responseId).toBe("resp_slash");
  });

  it("skill receipt also hydrates a user-echo bubble before the indicator", () => {
    const items: ConversationItem[] = [
      {
        id: "sc_1",
        response_id: "resp_slash",
        type: "slash_command",
        status: "completed",
        kind: "skill",
        name: "oncall",
        arguments: "file-bug",
        model: "claude-native-ui",
        created_by: "alice@example.com",
      },
    ];
    const blocks = itemsToBlocks(items);
    // Echo precedes the indicator: the receipt is the only transcript
    // record of the user's send, so on reload the typed message must
    // re-materialize as a user bubble, not vanish behind the banner.
    expect(blocks.map((b) => b.type)).toEqual(["user_message", "slash_command"]);
    const echo = blocks[0] as UserMessageBlock;
    expect(echo.content).toEqual([{ type: "input_text", text: "/oncall file-bug" }]);
    // Derived id must match the live reducer's echo so snapshot
    // reconcile dedupes instead of double-rendering the bubble.
    expect(echo.ctx.itemId).toBe("sc_1:user");
    expect(echo.ctx.responseId).toBe("resp_slash");
    // Authorship carries over for shared-session labels.
    expect(echo.ctx.createdBy).toBe("alice@example.com");
  });

  it("kind='command' propagates through the translator (and gets no user echo)", () => {
    // Surfaced CLI built-ins (``/effort``, ``/clear``, …) flow through
    // the same SlashCommandItem path with kind="command" so the
    // renderer can switch the prefix label.
    const items: ConversationItem[] = [
      {
        id: "sc_cmd",
        response_id: "resp_cmd",
        type: "slash_command",
        status: "completed",
        kind: "command",
        name: "effort",
        arguments: "high",
        model: "claude-native-ui",
      },
    ];
    const blocks = itemsToBlocks(items);
    // Command receipts are state changes, not prose — indicator only.
    expect(blocks.map((b) => b.type)).toEqual(["slash_command"]);
    const slash = blocks.find((b): b is SlashCommandBlock => b.type === "slash_command");
    expect(slash).toBeDefined();
    expect(slash!.kind).toBe("command");
    expect(slash!.name).toBe("effort");
  });

  it("normalises a missing output field to null (typical Skill case)", () => {
    // Server omits `output` via exclude_none; translator must coerce
    // to `null` so the renderer's `output !== null` branch is sound.
    // Also: a missing ``kind`` defaults to ``"skill"`` so items
    // persisted before the field was added still render.
    const items: ConversationItem[] = [
      {
        id: "sc_2",
        response_id: "resp_slash",
        type: "slash_command",
        status: "completed",
        name: "dev-productivity:simplify",
        arguments: "",
        model: "claude-native-ui",
      },
    ];
    const blocks = itemsToBlocks(items);
    const slash = blocks.find((b): b is SlashCommandBlock => b.type === "slash_command");
    expect(slash).toBeDefined();
    expect(slash!.kind).toBe("skill");
    expect(slash!.output).toBeNull();
    expect(slash!.arguments).toBe("");
    // Default-skill items get the user echo too; no args → no trailing
    // space artifact in the reconstructed text.
    const echo = blocks.find((b): b is UserMessageBlock => b.type === "user_message");
    expect(echo).toBeDefined();
    expect(echo!.content).toEqual([{ type: "input_text", text: "/dev-productivity:simplify" }]);
  });

  it("compaction item produces a CompactionBlock inline (no synthetic turn)", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "First"),
      assistantMessage("resp_1", "Reply 1"),
      {
        id: "comp_1",
        response_id: "resp_compact",
        type: "compaction",
        status: "completed",
        summary: "Older context summarized",
      },
      userMessage("resp_2", "Continue"),
      assistantMessage("resp_2", "Sure."),
    ];
    const blocks = itemsToBlocks(items);
    const compactions = blocks.filter((b): b is CompactionBlock => b.type === "compaction");
    expect(compactions.length).toBe(1);
    expect(compactions[0]!.ctx.responseId).toBe("resp_compact");
    expect(compactions[0]!.ctx.itemId).toBe("comp_1");
  });
});

describe("itemsToBlocks — edge cases", () => {
  it("assistant message with empty content → TextDone with empty fullText", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Say nothing"),
      {
        id: "msg_empty",
        response_id: "resp_1",
        type: "message",
        role: "assistant",
        status: "completed",
        model: "test",
        content: [],
      },
    ];
    const blocks = itemsToBlocks(items);
    const td = blocks.find((b): b is TextDone => b.type === "text_done");
    expect(td?.fullText).toBe("");
  });

  it("user-only message (no assistant response yet) → just one UserMessageBlock", () => {
    const items: ConversationItem[] = [userMessage("resp_1", "Just asking")];
    const blocks = itemsToBlocks(items);
    expect(blocks.length).toBe(1);
    expect(blocks[0]!.type).toBe("user_message");
  });

  it("unknown future item types are silently skipped", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Hello"),
      {
        id: "fut_1",
        response_id: "resp_1",
        type: "future_thing",
        status: "completed",
      } as ConversationItem,
      assistantMessage("resp_1", "Hi"),
    ];
    const blocks = itemsToBlocks(items);
    // The unknown item is dropped; only user_message + text_done survive.
    expect(blocks.map((b) => b.type)).toEqual(["user_message", "text_done"]);
  });

  it("hides the compaction summary message injected after /compact", () => {
    const items: ConversationItem[] = [
      userMessage("r1", "hello", "msg_1"),
      assistantMessage("r1", "hi there", "msg_2"),
      // Compaction summary message — should be hidden
      userMessage(
        "r2",
        "This session is being continued from a previous conversation that ran out of context. The summary below covers the earlier portion of the conversation.\n\nSummary:\n1. User asked hello.",
        "msg_compact_summary",
      ),
      // Normal message after compaction — should be visible
      userMessage("r3", "what next?", "msg_3"),
    ];
    const blocks = itemsToBlocks(items);
    const userBlocks = blocks.filter((b) => b.type === "user_message") as UserMessageBlock[];
    // The compaction summary should be hidden; only "hello" and "what next?" remain
    expect(userBlocks).toHaveLength(2);
    const texts = userBlocks.map((b) => b.content.map((c) => ("text" in c ? c.text : "")).join(""));
    expect(texts).toContain("hello");
    expect(texts).toContain("what next?");
    expect(texts.some((t) => t.includes("continued from a previous conversation"))).toBe(false);
  });
});

describe("task markers", () => {
  it("become chat notices, placed and folded like sub-agent markers", () => {
    const marker = {
      id: "item_marker",
      type: "resource_event",
      response_id: "journal_abc",
      event_type: "session.journal.task",
      resource_type: "journal",
      resource_id: "deploy",
      resource: {
        name: "Deploy the swap",
        status: "started",
        text: null,
        entry_id: "e1",
        native: false,
      },
    } as unknown as ConversationItem;
    expect(itemsToBlocks([marker])).toMatchObject([
      { type: "native_tool", toolType: "subagent_activity", data: { resource_id: "deploy" } },
    ]);
  });
});

describe("itemsToBlocks — Claude sub-agent handback", () => {
  it("shows the handed-back report as the answer and hides the delivery receipt", () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "Audit the tests"),
      functionCall("resp_1", "c1", "Bash", { command: "ls" }),
      functionCallOutput("resp_1", "c1", "tests"),
      functionCall("resp_1", "c2", "SubagentHandback", { message: "**Audit** done." }, "fc_c2"),
      functionCallOutput("resp_1", "c2", '{"success":true,"message":"Report delivered."}'),
    ];
    const blocks = itemsToBlocks(items);
    expect(blocks.map((b) => b.type)).toEqual([
      "user_message",
      "tool_group",
      "tool_result",
      "text_done",
    ]);
    const answer = blocks[3] as TextDone;
    expect(answer.fullText).toBe("**Audit** done.");
    expect(answer.ctx.itemId).toBe("fc_c2");
  });

  it("keeps a handback with no report as an ordinary tool row", () => {
    const items: ConversationItem[] = [
      functionCall("resp_1", "c1", "SubagentHandback", { message: "  " }),
      functionCallOutput("resp_1", "c1", "ok"),
    ];
    expect(itemsToBlocks(items).map((b) => b.type)).toEqual(["tool_group", "tool_result"]);
  });
});
