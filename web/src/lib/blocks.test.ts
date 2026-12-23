import { describe, expect, it } from "vitest";
import type { AnyBlock, ElicitationBlock, ImageContentBlock, MessageContentBlock } from "./blocks";
import {
  attachmentLabel,
  hasPendingOwnChatAnswer,
  hasPendingOwnElicitation,
  imagePreview,
  pendingWorkflowQuestions,
  isPendingBlockingElicitation,
  isTextBlock,
  keyedAttachments,
  slashCommandDisplayName,
  slashCommandEchoText,
  structuredErrorFields,
} from "./blocks";

describe("slash command display names", () => {
  it.each([
    ["claude-native-ui:build-summary", "build-summary"],
    ["codex-native-ui:build-summary", "build-summary"],
    ["claude-native-ui:docs:review", "docs:review"],
    ["dev-productivity:simplify", "dev-productivity:simplify"],
    ["custom-native-ui:review", "custom-native-ui:review"],
    ["effort", "effort"],
    ["claude-native-ui:", "claude-native-ui:"],
    ["", ""],
  ])("displays %s as %s", (name, displayName) => {
    expect(slashCommandDisplayName(name)).toBe(displayName);
    expect(slashCommandEchoText(name, "")).toBe(`/${displayName}`);
    expect(slashCommandEchoText(name, "src/main.ts --verbose")).toBe(
      `/${displayName} src/main.ts --verbose`,
    );
  });
});

describe("structuredErrorFields", () => {
  it("keeps classified failures and informational notices intact", () => {
    const classified = {
      code: "executor_error",
      title: "The provider rejected the API key",
      cause: "The configured credential has expired.",
      remediation: "Update the provider credential.",
    };
    expect(structuredErrorFields(classified, "polly")).toEqual({
      title: classified.title,
      cause: classified.cause,
      remediation: classified.remediation,
    });
    expect(
      structuredErrorFields({ code: "unknown_error", source: "harness", level: "info" }, "polly"),
    ).toEqual({});
  });

  it.each([
    "runner_disconnected",
    "runner_failed_to_start",
    "required_terminal_exited",
    "terminal_launch_failed",
    "native_terminal_start_failed",
    "workspace_missing",
    "connection_error",
    "context_length_exceeded",
    "output_limit_exceeded",
    "rate_limit_exceeded",
    "codex_thread_reset",
    "internal_error",
    "native_policy_not_enforced",
    "model_change_not_applied",
  ])("preserves the specific or infrastructure headline for %s", (code) => {
    expect(structuredErrorFields({ code, source: "execution" }, "polly")).toEqual({});
  });

  it.each([
    "claude_prompt_pending",
    "claude_terminal_dialog_open",
    "claude_input_box_occupied",
    "claude_composer_not_cleared",
    "claude_message_not_accepted",
    "claude_terminal_not_ready",
    "claude_terminal_exited",
    "claude_terminal_not_advertised",
  ])("keeps the Claude refusal headline for %s from the harness", (code) => {
    expect(structuredErrorFields({ code, source: "harness" }, "claude-native-ui")).toEqual({});
  });

  it("keeps tool failures and errors with no agent identity generic", () => {
    expect(structuredErrorFields({ code: "timeout", source: "tool" }, "polly")).toEqual({});
    expect(structuredErrorFields({ code: "RuntimeError", source: "tool" }, "polly")).toEqual({});
    expect(structuredErrorFields({ code: "executor_error" }, " ")).toEqual({});
  });
});

// `input_image` blocks arrive from the composer (file_id) and from imported
// sessions (inline `image_url`, or malformed): neither may blank a transcript.

describe("imagePreview", () => {
  it("renders an uploaded attachment from its file id", () => {
    expect(imagePreview({ type: "input_image", file_id: "file_1", filename: "shot.png" })).toEqual({
      kind: "uploaded",
      fileId: "file_1",
      alt: "shot.png",
    });
  });

  it("shows a chip while an upload is still in flight", () => {
    expect(imagePreview({ type: "input_image", file_id: "pending:shot.png" })).toEqual({
      kind: "pending",
      label: "shot.png",
    });
  });

  it("renders an imported inline data URI that carries no file id", () => {
    const src = "data:image/png;base64,iVBORw0KGgo=";
    expect(imagePreview({ type: "input_image", image_url: src })).toEqual({
      kind: "inline",
      src,
      alt: "Attached image",
    });
  });

  it("prefers the block's filename as the inline image's alt text", () => {
    const src = "data:image/png;base64,iVBORw0KGgo=";
    expect(imagePreview({ type: "input_image", image_url: src, filename: "shot.png" })).toEqual({
      kind: "inline",
      src,
      alt: "shot.png",
    });
  });

  it("falls back to a placeholder for a block with neither file id nor url", () => {
    expect(imagePreview({ type: "input_image" })).toEqual({
      kind: "unavailable",
      label: "Unavailable image",
    });
  });

  it("refuses a url scheme an <img> should never be pointed at", () => {
    // Imported transcripts are foreign data; only inline image bytes
    // become an `src`.
    expect(imagePreview({ type: "input_image", image_url: "javascript:alert(1)" })).toEqual({
      kind: "unavailable",
      label: "Unavailable image",
    });
    expect(imagePreview({ type: "input_image", image_url: "data:text/html,<script>" })).toEqual({
      kind: "unavailable",
      label: "Unavailable image",
    });
  });

  it("refuses a remote url so an import never fetches attacker-chosen bytes", () => {
    // A remote `src` would be a read receipt for every viewer of the session.
    expect(
      imagePreview({ type: "input_image", image_url: "https://attacker.example/pixel.png" }),
    ).toEqual({
      kind: "unavailable",
      label: "Unavailable image",
    });
    expect(
      imagePreview({
        type: "input_image",
        image_url: "http://attacker.example/pixel.png",
        filename: "shot.png",
      }),
    ).toEqual({
      kind: "unavailable",
      label: "shot.png",
    });
  });

  // Imported blocks are copied verbatim as plain dicts, so any field may hold any
  // type; a non-string counts as absent rather than throwing during render.
  it("ignores a file id that is not a string", () => {
    const block = { type: "input_image", file_id: 12345 } as unknown as ImageContentBlock;
    expect(imagePreview(block)).toEqual({ kind: "unavailable", label: "Unavailable image" });
  });

  it("ignores an image url that is not a string", () => {
    const block = {
      type: "input_image",
      image_url: { url: "data:image/png;base64,iVBORw0KGgo=" },
    } as unknown as ImageContentBlock;
    expect(imagePreview(block)).toEqual({ kind: "unavailable", label: "Unavailable image" });
  });

  it("ignores a filename that is not a string", () => {
    const src = "data:image/png;base64,iVBORw0KGgo=";
    expect(
      imagePreview({
        type: "input_image",
        image_url: src,
        filename: 7,
      } as unknown as ImageContentBlock),
    ).toEqual({ kind: "inline", src, alt: "Attached image" });
    expect(
      imagePreview({
        type: "input_image",
        file_id: "file_1",
        filename: { name: "shot.png" },
      } as unknown as ImageContentBlock),
    ).toEqual({ kind: "uploaded", fileId: "file_1", alt: "file_1" });
  });

  it("ignores array-valued fields", () => {
    const block = {
      type: "input_image",
      file_id: ["file_1"],
      image_url: ["data:image/png;base64,iVBORw0KGgo="],
      filename: ["shot.png"],
    } as unknown as ImageContentBlock;
    expect(imagePreview(block)).toEqual({ kind: "unavailable", label: "Unavailable image" });
  });

  it("still labels a pending upload whose filename is not a string", () => {
    const block = {
      type: "input_image",
      file_id: "pending:shot.png",
      filename: 42,
    } as unknown as ImageContentBlock;
    expect(imagePreview(block)).toEqual({ kind: "pending", label: "shot.png" });
  });
});

describe("attachmentLabel", () => {
  it("prefers the filename, then the file id", () => {
    expect(attachmentLabel({ filename: "notes.pdf", file_id: "file_1" })).toBe("notes.pdf");
    expect(attachmentLabel({ file_id: "file_1" })).toBe("file_1");
    expect(attachmentLabel({})).toBe("Attachment");
  });

  // An imported transcript is copied verbatim, so either field can hold any
  // type; a non-string must never reach the chip as a React child.
  it("falls back to the generic label when a field is not a string", () => {
    const cases = [
      { filename: { name: "notes.pdf" } },
      { filename: ["notes.pdf"] },
      { file_id: 42 },
      { filename: null, file_id: 42 },
    ] as unknown as { file_id?: string; filename?: string }[];
    for (const block of cases) {
      expect(attachmentLabel(block)).toBe("Attachment");
    }
  });

  it("still uses a string file id when the filename is not a string", () => {
    const block = { filename: 42, file_id: "file_1" } as unknown as {
      file_id?: string;
      filename?: string;
    };
    expect(attachmentLabel(block)).toBe("file_1");
  });
});

describe("isTextBlock", () => {
  it("accepts a text block that really carries text", () => {
    expect(isTextBlock({ type: "input_text", text: "hi" })).toBe(true);
  });

  it("rejects other block types and a non-string text", () => {
    expect(isTextBlock({ type: "input_file", filename: "notes.pdf" })).toBe(false);
    const block = { type: "input_text", text: { parts: ["hi"] } } as unknown as MessageContentBlock;
    expect(isTextBlock(block)).toBe(false);
  });
});

describe("pending elicitation checks", () => {
  const card: ElicitationBlock = {
    type: "elicitation",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_1", itemId: null },
    elicitationId: "elic_1",
    targetSessionId: null,
    message: "Codex needs input",
    phase: "codex_request_user_input",
    policyName: "codex_native_request_user_input",
    contentPreview: "{}",
    requestedSchema: {},
    url: null,
    status: "pending",
    response: null,
  };

  it("isPendingBlockingElicitation counts only a pending card the turn waits on", () => {
    expect(isPendingBlockingElicitation(card)).toBe(true);
    expect(isPendingBlockingElicitation({ ...card, isBlocking: false })).toBe(false);
    expect(isPendingBlockingElicitation({ ...card, status: "responded" })).toBe(false);
    const responseEnd = { type: "response_end", ctx: card.ctx, status: "pending", response: null };
    expect(isPendingBlockingElicitation(responseEnd as AnyBlock)).toBe(false);
  });

  it("hasPendingOwnElicitation counts only this session's own blocking card", () => {
    expect(hasPendingOwnElicitation([card], "conv_1")).toBe(true);
    expect(hasPendingOwnElicitation([{ ...card, isBlocking: false }], "conv_1")).toBe(false);
    expect(hasPendingOwnElicitation([{ ...card, targetSessionId: "conv_child" }], "conv_1")).toBe(
      false,
    );
  });

  it("hasPendingOwnChatAnswer leaves out a prompt answered in the terminal", () => {
    const terminal = { ...card, elicitationId: "elic_terminal", terminalPrompt: true as const };
    expect(hasPendingOwnElicitation([terminal], "conv_1")).toBe(true);
    expect(hasPendingOwnChatAnswer([terminal], "conv_1")).toBe(false);
    expect(hasPendingOwnChatAnswer([terminal, card], "conv_1")).toBe(true);
  });

  it("pendingWorkflowQuestions pairs each of the session's own workflow questions with its task", () => {
    const question = { ...card, phase: "workflow_request_input", journalStep: "deploy" };
    expect(
      pendingWorkflowQuestions(
        [
          question,
          { ...question, elicitationId: "elic_2", journalStep: "docs" },
          // Answered, another kind of prompt, a sub-agent's mirrored question, and one with no task.
          { ...question, elicitationId: "elic_3", journalStep: "lint", status: "responded" },
          { ...card, elicitationId: "elic_4" },
          { ...question, elicitationId: "elic_5", targetSessionId: "conv_child" },
          { ...question, elicitationId: "elic_6", journalStep: undefined },
        ],
        "conv_1",
      ),
    ).toEqual([
      ["deploy", "elic_1"],
      ["docs", "elic_2"],
    ]);
  });
});

describe("keyedAttachments", () => {
  it("keys an attachment by its own identity", () => {
    expect(keyedAttachments([{ id: "file_1" }], (a) => a.id)).toEqual([
      { key: "file_1", item: { id: "file_1" } },
    ]);
  });

  it("disambiguates the same file attached twice", () => {
    const keys = keyedAttachments([{ id: "file_1" }, { id: "file_1" }], (a) => a.id).map(
      (entry) => entry.key,
    );
    expect(new Set(keys).size).toBe(2);
  });

  it("keys attachments that identify themselves with nothing at all", () => {
    const keys = keyedAttachments([{}, {}], () => undefined).map((entry) => entry.key);
    expect(new Set(keys).size).toBe(2);
  });

  it("bounds the key so a megabyte data URI never becomes one", () => {
    const src = `data:image/png;base64,${"A".repeat(5000)}`;
    const [entry] = keyedAttachments([{ src }], (a) => a.src);
    expect(entry.key.length).toBeLessThanOrEqual(96);
  });

  // An imported block's fields are unvalidated, so the identity callback can
  // hand back any type; keys must stay strings and stay distinct.
  it("keys attachments whose identity is not a string", () => {
    const items = [
      { type: "input_image", file_id: 12345 },
      { type: "input_image", image_url: { url: "data:image/png;base64,iVBORw0KGgo=" } },
      { type: "input_image", filename: ["shot.png"] },
      { type: "input_image", file_id: 12345 },
    ] as unknown as ImageContentBlock[];
    const keys = keyedAttachments(items, (img) => img.file_id ?? img.image_url ?? img.filename).map(
      (entry) => entry.key,
    );
    expect(keys.every((key) => typeof key === "string")).toBe(true);
    expect(new Set(keys).size).toBe(items.length);
  });
});
