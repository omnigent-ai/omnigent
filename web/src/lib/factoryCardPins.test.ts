// Guards which bubbles keep a Factory role's cards in its reply: a user message the transcript
// doesn't hold yet, shown below the newest reply, as the chat's own builders make and place it.
import { describe, expect, it, vi } from "vitest";
import {
  buildPendingBubbles,
  buildRateLimitedBubbles,
  withUncommittedUserBubbles,
} from "@/components/chat/chatBubbleParts";
import { showsUncommittedBelowReply } from "./factoryCardPins";
import type { Bubble } from "./renderItems";

const said: Bubble = {
  kind: "user",
  itemId: "user_1",
  content: [{ type: "input_text", text: "Set up my project" }],
};
const replied: Bubble = {
  kind: "assistant",
  responseId: "resp_1",
  stableId: "resp_1",
  lifecycle: "completed",
  error: null,
  items: [],
};
const chat = [said, replied];
const next = [{ type: "input_text" as const, text: "Now the team" }];
const failedUpload = {
  tempId: "pend_upload",
  content: [{ type: "input_file" as const, file_id: "pending:notes.txt", filename: "notes.txt" }],
  createdAtS: 1,
  uploadFailure: {
    fileId: "pending:notes.txt",
    message: "Too big",
    retry: vi.fn(),
    stableId: "stable_upload",
    remove: vi.fn(),
  },
};
const rateLimited = {
  queueId: "q_1",
  text: "Now the team",
  conversationId: "conv_1",
  rateLimit: { retries: 1, resendAt: null, order: 1 },
};

describe("showsUncommittedBelowReply", () => {
  it("is false while the chat shows only committed messages", () => {
    expect(showsUncommittedBelowReply([])).toBe(false);
    expect(showsUncommittedBelowReply(chat)).toBe(false);
  });

  it.each<[string, () => Bubble[]]>([
    [
      "still sending",
      () => [...chat, ...buildPendingBubbles([{ tempId: "pend_1", content: next }], null)],
    ],
    ["whose upload failed", () => withUncommittedUserBubbles(chat, [], [], null, [failedUpload])],
    [
      "that wasn't delivered",
      () => withUncommittedUserBubbles(chat, [], [{ pendingId: "pending_1", content: next }], null),
    ],
    [
      "queued behind a rate limit",
      () => [
        ...chat,
        ...buildRateLimitedBubbles([rateLimited], null, { retry: vi.fn(), remove: vi.fn() }),
      ],
    ],
  ])("is true with a message %s below the newest reply", (_, build) => {
    const bubbles = build();
    expect(bubbles).toHaveLength(3);
    expect(showsUncommittedBelowReply(bubbles)).toBe(true);
  });

  const newer: Bubble = { ...replied, responseId: "resp_2", stableId: "resp_2" };
  it.each<[string, Bubble[], string[]]>([
    [
      "a later message",
      [{ kind: "user", itemId: "user_2", content: next }, newer],
      ["user_1", "resp_1", "pending_0", "user_2", "resp_2"],
    ],
    ["a later reply", [newer], ["user_1", "resp_1", "pending_0", "resp_2"]],
  ])("is false for an undelivered message after an older reply, above %s", (_, later, shown) => {
    const earlier = { pendingId: "pending_0", content: next, precedingItemIds: ["msg_1"] };
    const committed = [said, { ...replied, itemIds: ["msg_1"] }, ...later];
    const bubbles = withUncommittedUserBubbles(committed, [], [earlier], null);
    const order = bubbles.map((bubble) =>
      bubble.kind === "user" ? bubble.itemId : bubble.kind === "assistant" ? bubble.responseId : "",
    );
    expect(order).toEqual(shown);
    expect(showsUncommittedBelowReply(bubbles)).toBe(false);
  });
});
