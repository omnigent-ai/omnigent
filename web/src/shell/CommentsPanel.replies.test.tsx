import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Comment } from "@/hooks/useComments";
import type { LocalReviewAnchor } from "@/lib/localReviewComments";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CommentsPanel } from "./CommentsPanel";

vi.mock("./CommentThread", () => ({ CommentThread: () => <div>Thread controls</div> }));
afterEach(cleanup);
function panel(enabled: boolean, overrides: Partial<Comment> = {}, enableReplyThreads?: boolean) {
  const comment: Comment = {
    id: "c",
    conversation_id: "s",
    body: "Original comment",
    status: "draft",
    start_index: 0,
    end_index: 1,
    created_at: 0,
    created_by: null,
    reply_count: 4,
    path: "src/example.ts",
    updated_at: 0,
    anchor_content: null,
    ...overrides,
  };
  render(
    <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, comment_replies: enabled }}>
      <CommentsPanel
        enableReplyThreads={enableReplyThreads}
        comments={[comment]}
        addressedComments={[]}
        activeSelection={null}
        onAddComment={vi.fn()}
        onAddressAll={vi.fn()}
        onEditComment={vi.fn()}
        onDeleteComment={vi.fn()}
        onClickComment={vi.fn()}
        canAddress={false}
        addressPending={false}
      />
    </CapabilitiesProvider>,
  );
}
it("keeps the original card without thread controls when capability is absent", () => {
  panel(false, {}, true);
  expect(screen.getByText("Original comment")).toBeTruthy();
  expect(screen.queryByText("Thread controls")).toBeNull();
});
it("mounts threads when supported", () => {
  panel(true, {}, true);
  expect(screen.getByText("Thread controls")).toBeTruthy();
});
it("excludes local PR review comments", () => {
  const anchor: LocalReviewAnchor = {
    pr_url: "https://github.com/example/repo/pull/1",
    side: "RIGHT",
    line: 1,
    start_line: null,
    head_sha: "head",
    base_sha: "base",
  };
  panel(true, { anchor_metadata: anchor }, true);
  expect(screen.queryByText("Thread controls")).toBeNull();
});

it("keeps gadget comments outside session threads by default", () => {
  panel(true, { conversation_id: "", path: "index.html" }, undefined);
  expect(screen.getByText("Original comment")).toBeTruthy();
  expect(screen.queryByText("Thread controls")).toBeNull();
});
