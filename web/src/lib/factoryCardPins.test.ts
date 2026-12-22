// Guards which bubbles keep a Factory role's cards in its reply: any user message the
// transcript doesn't hold yet, as the chat's own builders make it.
import { describe, expect, it, vi } from "vitest";
import {
  buildPendingBubbles,
  buildRateLimitedBubbles,
  buildUndeliveredBubbles,
  withUncommittedUserBubbles,
} from "@/components/chat/chatBubbleParts";
import { hasUncommittedUserBubble } from "./factoryCardPins";
import type { Bubble } from "./renderItems";

const said: Bubble = {
  kind: "user",
  itemId: "user_1",
  content: [{ type: "input_text", text: "Set up my project" }],
};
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

describe("hasUncommittedUserBubble", () => {
  it("is false while the chat shows only committed messages", () => {
    expect(hasUncommittedUserBubble([])).toBe(false);
    expect(hasUncommittedUserBubble([said])).toBe(false);
  });

  it.each<[string, () => Bubble[]]>([
    ["still sending", () => buildPendingBubbles([{ tempId: "pend_1", content: next }], null)],
    ["whose upload failed", () => withUncommittedUserBubbles([], [], [], null, [failedUpload])],
    [
      "the launch never delivered",
      () => buildUndeliveredBubbles([{ pendingId: "pending_1", content: next }], null),
    ],
    [
      "queued behind a rate limit",
      () => buildRateLimitedBubbles([rateLimited], null, { retry: vi.fn(), remove: vi.fn() }),
    ],
  ])("is true with a message %s", (_, build) => {
    const uncommitted = build();
    expect(uncommitted).toHaveLength(1);
    expect(hasUncommittedUserBubble([said, ...uncommitted])).toBe(true);
  });
});
