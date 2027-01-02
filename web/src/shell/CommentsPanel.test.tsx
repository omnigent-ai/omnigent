// Tests for CommentsPanel copy-comment-link affordance.
//
// Coverage:
//   1. Link button appears for each open comment when onCopyCommentLink is supplied.
//   2. Clicking the link button fires onCopyCommentLink with the correct comment ID.
//   3. Link button appears for addressed comments too (after switching the tab).
//   4. No link button is rendered when onCopyCommentLink is omitted.

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Comment } from "@/hooks/useComments";
import { getCurrentAuthorId } from "@/lib/identity";
import type { ActiveSelection } from "./codeViewerHelpers";
import { CommentsPanel, type CommentsPanelProps } from "./CommentsPanel";
import { stubMatchMedia } from "@/test-helpers/matchMedia";

// CommentsPanel reads the current user's identity (getCurrentAuthorId) to
// decide whose comments expose Edit/Delete. Mock it so author-ownership tests
// can pin "who am I". The default null mirrors single-user/local mode and an
// unresolved identity, which is what the pre-existing (null-author) fixtures
// below rely on — under that default every comment is treated as own.
vi.mock("@/lib/identity", () => ({
  getCurrentAuthorId: vi.fn<() => string | null>(() => null),
  getCurrentUserId: () => null,
}));
const mockGetCurrentAuthorId = vi.mocked(getCurrentAuthorId);
const originalMatchMedia = window.matchMedia;

function setDesktopViewport(matches: boolean): void {
  stubMatchMedia({ width: matches ? 1280 : 390 });
}

// ── Helpers ───────────────────────────────────────────────────────────────────

function makeComment(
  id: string,
  status: Comment["status"] = "draft",
  range: { start_index: number; end_index: number } = { start_index: 0, end_index: 5 },
): Comment {
  return {
    id,
    conversation_id: "conv_1",
    path: "file.py",
    start_index: range.start_index,
    end_index: range.end_index,
    body: `Comment ${id}`,
    status,
    created_at: 0,
    updated_at: 0,
    anchor_content: "hello",
    created_by: null,
  };
}

/** Minimal prop set for CommentsPanel — only the fields under test vary. */
function renderPanel(
  comments: Comment[],
  addressedComments: Comment[],
  onCopyCommentLink?: (id: string) => void,
) {
  return render(
    <CommentsPanel
      comments={comments}
      addressedComments={addressedComments}
      activeSelection={null}
      onAddComment={vi.fn()}
      onAddressAll={vi.fn()}
      onEditComment={vi.fn()}
      onDeleteComment={vi.fn()}
      onClickComment={vi.fn()}
      canAddress={false}
      addressPending={false}
      onCopyCommentLink={onCopyCommentLink}
    />,
  );
}

beforeEach(() => setDesktopViewport(true));

afterEach(() => {
  cleanup();
  window.matchMedia = originalMatchMedia;
});

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("CommentsPanel close control", () => {
  it("closes through its header control when onClose is given", () => {
    setDesktopViewport(false);
    const onClose = vi.fn();
    render(
      <CommentsPanel
        comments={[]}
        addressedComments={[]}
        activeSelection={null}
        onAddComment={vi.fn()}
        onAddressAll={vi.fn()}
        onEditComment={vi.fn()}
        onDeleteComment={vi.fn()}
        onClickComment={vi.fn()}
        canAddress={false}
        addressPending={false}
        onClose={onClose}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Close comments" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("has no close control when onClose is not given", () => {
    renderPanel([], []);
    expect(screen.queryByRole("button", { name: "Close comments" })).toBeNull();
  });

  it.each([
    [1180, true],
    [1181, false],
  ])("at %ipx wide shows the close control only below md: %s", (innerWidth, shown) => {
    const original = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { configurable: true, value: innerWidth });
    stubMatchMedia({ width: innerWidth });
    try {
      render(
        <CommentsPanel
          comments={[]}
          addressedComments={[]}
          activeSelection={null}
          onAddComment={vi.fn()}
          onAddressAll={vi.fn()}
          onEditComment={vi.fn()}
          onDeleteComment={vi.fn()}
          onClickComment={vi.fn()}
          canAddress={false}
          addressPending={false}
          onClose={vi.fn()}
        />,
      );
      const close = screen.queryByRole("button", { name: "Close comments" });
      expect(close !== null).toBe(shown);
    } finally {
      Object.defineProperty(window, "innerWidth", { configurable: true, value: original });
    }
  });
});

describe("CommentsPanel copy-comment-link", () => {
  it("shows a link button for each open comment when onCopyCommentLink is provided", () => {
    renderPanel([makeComment("c1"), makeComment("c2")], [], vi.fn());

    // Two open comments → two link buttons. Failure means onCopyCommentLink
    // was not wired through CommentsPanel → CommentCard, or the button was not rendered.
    const linkButtons = screen.getAllByRole("button", {
      name: "Copy link to comment",
    });
    expect(linkButtons).toHaveLength(2);
  });

  it("calls onCopyCommentLink with the correct comment ID when the link button is clicked", () => {
    const onCopyCommentLink = vi.fn();
    renderPanel([makeComment("c1")], [], onCopyCommentLink);

    fireEvent.click(screen.getByRole("button", { name: "Copy link to comment" }));

    // Must receive "c1", not undefined or a different ID.
    // Failure: callback not called, or wrong argument passed (e.g. the full Comment object).
    expect(onCopyCommentLink).toHaveBeenCalledTimes(1);
    expect(onCopyCommentLink).toHaveBeenCalledWith("c1");
  });

  it("shows a link button for addressed comments after switching to the Sent tab", () => {
    const addressedComment = makeComment("c2", "addressed");
    const onCopyCommentLink = vi.fn();
    renderPanel([], [addressedComment], onCopyCommentLink);

    // The default view is "Open". Addressed comments are hidden until the user
    // clicks the Sent tab.
    expect(screen.queryByRole("button", { name: "Copy link to comment" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /sent/i }));

    // After switching tabs, the addressed comment is visible and has a link button.
    // Failure: onCopyLink was not passed to CommentCard for addressed comments.
    const linkButton = screen.getByRole("button", { name: "Copy link to comment" });
    expect(linkButton).toBeInTheDocument();

    // The addressed list is a SEPARATE onCopyLink call site from the open list,
    // so verify it fires with the addressed comment's own ID (not the open path's).
    fireEvent.click(linkButton);
    expect(onCopyCommentLink).toHaveBeenCalledTimes(1);
    expect(onCopyCommentLink).toHaveBeenCalledWith("c2");
  });

  it("does not show any link buttons when onCopyCommentLink is not provided", () => {
    // Without a handler, no link button should be rendered — the prop is optional.
    // Failure: button was rendered unconditionally, ignoring the absence of the prop.
    renderPanel([makeComment("c1")], []);

    expect(screen.queryByRole("button", { name: "Copy link to comment" })).toBeNull();
  });
});

// ── Read-only collaborator gating (canComment) ────────────────────────────────
//
// A shared session opened by a read-only collaborator (permission level 1)
// renders the panel with canComment=false. The panel must then suppress every
// mutation affordance — add-comment form, per-comment Edit, per-comment
// Delete — while still letting the viewer read comments and copy links.
// Edit-or-higher collaborators (canComment=true, the default) keep all of them.

// A fresh selection whose range matches no existing comment, so the panel's
// "add a comment here" form becomes eligible to render (gated on canComment).
const FRESH_SELECTION: ActiveSelection = {
  start_index: 10,
  end_index: 20,
  anchor_content: "selected text",
};

function renderGated(opts: {
  canComment?: boolean;
  canEdit?: boolean;
  comments?: Comment[];
  activeSelection?: ActiveSelection | null;
  handlers?: Partial<{
    onAddComment: (body: string) => void;
    onEditComment: (id: string, body: string) => void;
    onDeleteComment: (id: string) => void;
  }>;
}) {
  return render(
    <CommentsPanel
      comments={opts.comments ?? []}
      addressedComments={[]}
      activeSelection={opts.activeSelection ?? null}
      onAddComment={opts.handlers?.onAddComment ?? vi.fn()}
      onAddressAll={vi.fn()}
      onEditComment={opts.handlers?.onEditComment ?? vi.fn()}
      onDeleteComment={opts.handlers?.onDeleteComment ?? vi.fn()}
      onClickComment={vi.fn()}
      canAddress={false}
      addressPending={false}
      canComment={opts.canComment ?? opts.canEdit}
      canEdit={opts.canEdit}
      onCopyCommentLink={vi.fn()}
    />,
  );
}

describe("CommentsPanel read-only collaborator gating", () => {
  it("shows the read-only banner when canComment is false", () => {
    renderGated({ canComment: false });
    expect(screen.getByText("You have read-only access to this session.")).toBeInTheDocument();
  });

  it("does not show the read-only banner for editors (canComment true)", () => {
    renderGated({ canComment: true });
    expect(screen.queryByText("You have read-only access to this session.")).toBeNull();
  });

  it("hides the add-comment form for a fresh selection when read-only", () => {
    // With a fresh selection an editor would get the compose form; a
    // read-only viewer must not, so they cannot create comments at all.
    renderGated({ canComment: false, activeSelection: FRESH_SELECTION });
    expect(screen.queryByPlaceholderText("Add a comment…")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add Comment" })).toBeNull();
  });

  it("shows the add-comment form for the same selection when editing is allowed", () => {
    renderGated({ canComment: true, activeSelection: FRESH_SELECTION });
    expect(screen.getByPlaceholderText("Add a comment…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add Comment" })).toBeInTheDocument();
  });

  it("does not add the comment on the Enter that confirms an IME candidate", () => {
    const onAddComment = vi.fn();
    renderGated({ canEdit: true, activeSelection: FRESH_SELECTION, handlers: { onAddComment } });
    const box = screen.getByPlaceholderText("Add a comment…");
    fireEvent.change(box, { target: { value: "漢字" } });

    // Chrome flags the confirming Enter with keyCode 229; Safari sends a plain
    // Enter before compositionend, so only the tracked composition catches it.
    fireEvent.keyDown(box, { key: "Enter", keyCode: 229 });
    fireEvent.compositionStart(box);
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.compositionEnd(box);
    expect(onAddComment).not.toHaveBeenCalled();

    fireEvent.keyDown(box, { key: "Enter" });
    expect(onAddComment).toHaveBeenCalledWith("漢字");
  });

  it("hides per-comment Edit and Delete actions when read-only", () => {
    renderGated({ canComment: false, comments: [makeComment("c1")] });
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });

  it("shows per-comment Edit and Delete actions for editors", () => {
    renderGated({ canComment: true, comments: [makeComment("c1")] });
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
  });

  it("still lets a read-only viewer read comments and copy links", () => {
    // Read-only gates *mutation*, not visibility — the comment body and
    // the copy-link affordance remain available.
    renderGated({ canComment: false, comments: [makeComment("c1")] });
    expect(screen.getByText("Comment c1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy link to comment" })).toBeInTheDocument();
  });
});

// ── Author-only edit/delete gating (created_by vs current user) ─────────────
//
// Even with edit access (canComment=true), a collaborator may only edit/delete
// their OWN comments. The panel compares each comment's created_by against
// getCurrentAuthorId and exposes Edit/Delete only on a match (the backend
// enforces this independently; the UI just hides the affordances). Comments
// with no recorded author (created_by null — legacy / single-user) stay
// editable by any editor.

/** A draft comment authored by `author`, otherwise identical to makeComment. */
function makeAuthoredComment(id: string, author: string | null): Comment {
  return { ...makeComment(id), created_by: author };
}

describe("CommentsPanel author-only edit/delete gating", () => {
  afterEach(() => {
    // Restore the default identity so later describe blocks (and any test
    // order) see the null-author behavior their fixtures assume.
    mockGetCurrentAuthorId.mockReturnValue(null);
  });

  it("shows Edit/Delete on the current user's own comment", () => {
    mockGetCurrentAuthorId.mockReturnValue("alice@example.com");
    renderGated({
      canComment: true,
      comments: [makeAuthoredComment("c1", "alice@example.com")],
    });
    // Alice authored c1 → her own affordances appear. Failure means
    // canModify rejected a self-authored comment (over-restriction).
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
  });

  it("hides Edit/Delete on another user's comment even with edit access", () => {
    mockGetCurrentAuthorId.mockReturnValue("bob@example.com");
    renderGated({
      canComment: true,
      comments: [makeAuthoredComment("c1", "alice@example.com")],
    });
    // Bob is an editor but did NOT author c1 → no mutation affordances.
    // Failure here is the actual bug being fixed: an editor able to edit or
    // delete another user's comment from the UI.
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
    // Reading and copy-link stay available — gating is on mutation only.
    expect(screen.getByText("Comment c1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy link to comment" })).toBeInTheDocument();
  });

  it("shows Edit/Delete on an authorless (legacy/single-user) comment", () => {
    mockGetCurrentAuthorId.mockReturnValue("bob@example.com");
    renderGated({
      canComment: true,
      comments: [makeAuthoredComment("c1", null)],
    });
    // created_by null → no author to protect, so any editor may modify,
    // matching the backend's `created_by is None` fallback. Failure would
    // mean legacy comments became uneditable after this change.
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
  });

  it("hides Edit/Delete on an authorless comment for a comment-only collaborator", () => {
    mockGetCurrentAuthorId.mockReturnValue("carol@example.com");
    renderGated({
      canComment: true,
      canEdit: false,
      comments: [makeAuthoredComment("c1", null), makeAuthoredComment("c2", "carol@example.com")],
    });
    // The server requires edit access to change an unattributed comment, so a
    // commenter only gets affordances on their own comment (c2).
    expect(screen.getAllByRole("button", { name: "Edit" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Delete" })).toHaveLength(1);
  });

  it("renders own-vs-others affordances correctly in a mixed-author list", () => {
    mockGetCurrentAuthorId.mockReturnValue("alice@example.com");
    renderGated({
      canComment: true,
      comments: [
        makeAuthoredComment("c1", "alice@example.com"),
        makeAuthoredComment("c2", "bob@example.com"),
      ],
    });
    // Exactly one Edit and one Delete button — Alice's c1 only, not Bob's c2.
    // A count of 2 would mean Bob's comment leaked mutation affordances; 0
    // would mean Alice's own comment was wrongly suppressed.
    expect(screen.getAllByRole("button", { name: "Edit" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Delete" })).toHaveLength(1);
  });
});

// ── Show more / less (long comment bodies) ──────────────────────────────────
//
// A long body is clamped to a few lines with a Google-Docs-style "Show more"
// toggle. jsdom does no layout (scrollHeight/clientHeight are 0), so we mock
// the element dimensions to simulate overflow vs. fit.

/**
 * Override layout metrics so the clamp-overflow check has real numbers
 * (jsdom does no layout). Returns a restore fn.
 *
 * scrollHeight/clientHeight live on `Element.prototype`, NOT on
 * `HTMLElement.prototype`, so there is no own descriptor to capture here —
 * we must DELETE the own property we add on restore, otherwise the mocked
 * value shadows the inherited getter for every later test in the suite.
 */
function mockLayoutMetrics(scrollHeight: number, clientHeight: number): () => void {
  const origScroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollHeight");
  const origClient = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientHeight");
  Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
    configurable: true,
    value: scrollHeight,
  });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", {
    configurable: true,
    value: clientHeight,
  });
  return () => {
    if (origScroll) Object.defineProperty(HTMLElement.prototype, "scrollHeight", origScroll);
    else delete (HTMLElement.prototype as { scrollHeight?: number }).scrollHeight;
    if (origClient) Object.defineProperty(HTMLElement.prototype, "clientHeight", origClient);
    else delete (HTMLElement.prototype as { clientHeight?: number }).clientHeight;
  };
}

const LONG_BODY =
  "This is a long comment body that overflows the collapsed clamp and needs a toggle.";

function makeCommentWithBody(id: string, body: string): Comment {
  return { ...makeComment(id), body };
}

describe("CommentsPanel show more / less", () => {
  it("shows a working Show more/less toggle when the body overflows the clamp", () => {
    // scrollHeight > clientHeight → the body is clamped, so the toggle appears.
    const restore = mockLayoutMetrics(200, 50);
    try {
      render(
        <CommentsPanel
          comments={[makeCommentWithBody("c1", LONG_BODY)]}
          addressedComments={[]}
          activeSelection={null}
          onAddComment={vi.fn()}
          onAddressAll={vi.fn()}
          onEditComment={vi.fn()}
          onDeleteComment={vi.fn()}
          onClickComment={vi.fn()}
          canAddress={false}
          addressPending={false}
        />,
      );

      // Collapsed: toggle reads "Show more" and the body carries the clamp class.
      const body = screen.getByText(LONG_BODY);
      expect(body.className).toContain("line-clamp-4");
      const toggle = screen.getByRole("button", { name: "Show more" });

      // Expand: clamp class drops and the label flips to "Show less".
      fireEvent.click(toggle);
      expect(body.className).not.toContain("line-clamp-4");
      expect(screen.getByRole("button", { name: "Show less" })).toBeInTheDocument();

      // Collapse again: back to clamped + "Show more".
      fireEvent.click(screen.getByRole("button", { name: "Show less" }));
      expect(body.className).toContain("line-clamp-4");
      expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
    } finally {
      restore();
    }
  });

  it("does not render a toggle when the body fits within the clamp", () => {
    // scrollHeight == clientHeight → no overflow, so no toggle is offered.
    const restore = mockLayoutMetrics(50, 50);
    try {
      render(
        <CommentsPanel
          comments={[makeCommentWithBody("c1", "short")]}
          addressedComments={[]}
          activeSelection={null}
          onAddComment={vi.fn()}
          onAddressAll={vi.fn()}
          onEditComment={vi.fn()}
          onDeleteComment={vi.fn()}
          onClickComment={vi.fn()}
          canAddress={false}
          addressPending={false}
        />,
      );

      expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Show less" })).toBeNull();
    } finally {
      restore();
    }
  });
});

describe("CommentsPanel emoji shortcodes", () => {
  it("shows :shortcode: emoji as glyphs and edits the body as typed", () => {
    renderGated({ canEdit: true, comments: [makeCommentWithBody("c1", "Ship it :rocket:")] });
    expect(screen.getByText("Ship it 🚀")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByRole("textbox")).toHaveValue("Ship it :rocket:");
  });
});

// ── Resize affordance (desktop-only width handle) ───────────────────────────
//
// The panel is resizable on desktop via a left-edge drag handle, and stacks
// full-width (no inline width, no handle) on a narrow/mobile viewport. Desktop
// vs mobile is decided from the canonical md media query.

describe("CommentsPanel resize affordance", () => {
  function withInnerWidth(width: number, run: () => void) {
    const orig = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { configurable: true, value: width });
    try {
      run();
    } finally {
      Object.defineProperty(window, "innerWidth", { configurable: true, value: orig });
    }
  }

  it("renders a resize handle and applies an inline width on desktop", () => {
    withInnerWidth(1280, () => {
      renderPanel([makeComment("c1")], []);

      // The separator is the divider gutter preceding the panel root, which
      // gets an explicit pixel width (default 240px) so it can be dragged wider.
      const handle = screen.getByRole("separator", { name: "Resize comments panel" });
      expect((handle.nextElementSibling as HTMLElement).style.width).toBe("240px");
    });
  });

  it("omits the handle and inline width on a narrow (mobile) viewport", () => {
    setDesktopViewport(false);
    withInnerWidth(500, () => {
      renderPanel([makeComment("c1")], []);
      // No drag handle, and the panel falls back to the w-full class (no inline width).
      expect(screen.queryByRole("separator", { name: "Resize comments panel" })).toBeNull();
      const panel = screen.getByText("Comments").closest("div")?.parentElement as HTMLElement;
      expect(panel.style.width).toBe("");
    });
  });
});

// ── Active-comment reveal (selecting a highlight in the file) ──────────────
//
// Selecting a highlighted range in the file sets activeSelection to that
// comment's range. The panel must reveal the matching open card or the new-
// comment form and scroll it into view. scrollIntoView isn't implemented in
// jsdom, so it's stubbed to record the call.

function panelWithSelection(
  comments: Comment[],
  addressedComments: Comment[],
  activeSelection: ActiveSelection | null,
  onClickComment = vi.fn(),
  projectOptions?: CommentsPanelProps["projectOptions"],
) {
  return (
    <CommentsPanel
      projectOptions={projectOptions}
      comments={comments}
      addressedComments={addressedComments}
      activeSelection={activeSelection}
      onAddComment={vi.fn()}
      onAddressAll={vi.fn()}
      onEditComment={vi.fn()}
      onDeleteComment={vi.fn()}
      onClickComment={onClickComment}
      canAddress={false}
      addressPending={false}
    />
  );
}

it("counts recovered edits immediately without replacing newer local typing", () => {
  const pendingEdits = new Set<string>();
  const comments = [makeComment("local"), makeComment("saved")];
  const panel = (editDrafts: Record<string, string>) =>
    panelWithSelection(comments, [], null, undefined, {
      level: 2,
      pendingEdits,
      selectionTooLong: false,
      selectionUnavailable: false,
      unanchoredIds: new Set(),
      draftBody: "",
      editDrafts,
      onEditDraftChange: vi.fn(),
      onDraftChange: vi.fn(),
      onStatus: vi.fn(),
      onReply: vi.fn(),
      onClearSelection: vi.fn(),
    });
  const { rerender } = render(panel({}));
  fireEvent.click(screen.getAllByRole("button", { name: "Edit comment" })[0]);
  const input = screen.getByLabelText("Edit file comment");
  fireEvent.change(input, { target: { value: "Newer local text" } });
  rerender(panel({ local: "Older saved text", saved: "Recovered edit" }));
  expect(input).toHaveValue("Newer local text");
  expect(screen.getByDisplayValue("Recovered edit")).toBeVisible();
  expect(pendingEdits).toEqual(new Set(["local", "saved"]));
});

function renderWithSelection(
  comments: Comment[],
  addressedComments: Comment[],
  activeSelection: ActiveSelection | null,
) {
  return render(panelWithSelection(comments, addressedComments, activeSelection));
}

/** Run pending requestAnimationFrame callbacks (the scroll effect defers via rAF). */
function flushRaf(): Promise<void> {
  return new Promise((resolve) => {
    requestAnimationFrame(() => resolve());
  });
}

describe("CommentsPanel active-comment reveal", () => {
  const originalScrollIntoView = Element.prototype.scrollIntoView;

  afterEach(() => {
    Element.prototype.scrollIntoView = originalScrollIntoView;
  });

  it("scrolls the active comment's card into view", async () => {
    const scrollSpy = vi.fn();
    Element.prototype.scrollIntoView = scrollSpy;

    const target = makeComment("c2", "draft", { start_index: 40, end_index: 60 });
    renderWithSelection([makeComment("c1"), target], [], {
      start_index: 40,
      end_index: 60,
      anchor_content: "hello",
      comment_id: "c2",
    });
    await flushRaf();

    // Only the matching card scrolls, and it scrolls without yanking layout
    // when already visible (block: nearest).
    expect(scrollSpy).toHaveBeenCalledTimes(1);
    expect(scrollSpy).toHaveBeenCalledWith({ block: "nearest", behavior: "smooth" });
  });

  it("keeps a new selection open when an addressed comment shares its range", async () => {
    Element.prototype.scrollIntoView = vi.fn();

    const addressed = makeComment("c2", "addressed", { start_index: 40, end_index: 60 });
    renderWithSelection([], [addressed], {
      start_index: 40,
      end_index: 60,
      anchor_content: "hello",
    });
    await flushRaf();

    expect(screen.getByPlaceholderText("Add a comment…")).toBeInTheDocument();
    expect(screen.queryByText("Comment c2")).not.toBeInTheDocument();
  });

  it("follows a selected comment into Sent once without locking the tabs", async () => {
    Element.prototype.scrollIntoView = vi.fn();

    // Matching ids model one comment changing status; only one tab renders at a time.
    const open = makeComment("c2", "draft", { start_index: 40, end_index: 60 });
    const addressed = makeComment("c2", "addressed", { start_index: 40, end_index: 60 });
    const activeSelection: ActiveSelection = {
      start_index: 40,
      end_index: 60,
      anchor_content: "hello",
      comment_id: "c2",
    };
    const { rerender } = renderWithSelection([open], [], activeSelection);

    rerender(panelWithSelection([], [addressed], activeSelection));
    await flushRaf();
    expect(screen.getByText("Comment c2")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Address All" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Open/ }));
    expect(screen.getByText("No open comments.")).toBeInTheDocument();

    rerender(panelWithSelection([], [{ ...addressed }], activeSelection));
    await flushRaf();
    expect(screen.getByText("No open comments.")).toBeInTheDocument();
  });

  it("activates an addressed comment when its card is clicked", () => {
    const addressed = makeComment("c2", "addressed");
    const onClickComment = vi.fn();
    render(panelWithSelection([], [addressed], null, onClickComment));

    fireEvent.click(screen.getByRole("button", { name: /^Sent/ }));
    fireEvent.click(screen.getByText("Comment c2"));

    expect(onClickComment).toHaveBeenCalledWith(addressed);
  });
});

// ── Resize handle geometry ────────────────────────────────────────────────────

describe("CommentsPanel resize divider gutter", () => {
  // jsdom has no layout engine, so these tests pin the structural invariants
  // that produce the geometry in a real browser: the gutter must be a flex
  // sibling BEFORE the panel root (i.e. between the viewer and the panel in
  // FileViewer's row) and outside every scroll/clip container, with its hit
  // overhang capped on both sides.
  const getSeparator = () => screen.getByRole("separator", { name: "Resize comments panel" });
  const dragOverlayPresent = () =>
    [...document.body.children].some(
      (c) => c instanceof HTMLElement && c.style.zIndex === "2147483647",
    );

  it("renders the gutter between the viewer and the panel, outside both scroll containers", () => {
    const { container } = renderPanel([makeComment("c1")], []);
    const separator = getSeparator();

    // First child of the split row slot, immediately followed by the panel
    // root — so in FileViewer's flex row it sits between viewer and panel.
    expect(container.firstElementChild).toBe(separator);
    const panelRoot = separator.nextElementSibling as HTMLElement;
    expect(panelRoot).not.toBeNull();
    expect(panelRoot.contains(separator)).toBe(false);

    // The panel root clips its own content again; the gutter must sit outside
    // every clipping/scrolling ancestor or its hit slivers would be cut off.
    expect(panelRoot.className).toMatch(/overflow-hidden/);
    expect(separator.closest(".overflow-hidden, .overflow-y-auto")).toBeNull();
  });

  it("caps the hit overhang over the viewer and the panel content", () => {
    renderPanel([makeComment("c1")], [makeComment("c2", "addressed")]);
    const style = getSeparator().style;

    // Slivers: ≤10px over the viewer (a 14px scrollbar keeps its majority),
    // ≤8px inward (within the panel's 12px content gutter).
    expect(-parseFloat(style.marginLeft)).toBeLessThanOrEqual(10);
    expect(-parseFloat(style.marginRight)).toBeLessThanOrEqual(8);

    // Pressing and tapping a tab must interact with the tab, not the handle:
    // no drag overlay appears and the tab actually switches.
    const addressedTab = screen.getByRole("button", { name: /sent/i });
    fireEvent.pointerDown(addressedTab);
    expect(dragOverlayPresent()).toBe(false);
    fireEvent.click(addressedTab);
    expect(screen.getByText("Comment c2")).toBeInTheDocument();
  });

  it("keeps the painted strip slim inside the gutter's layout footprint", () => {
    renderPanel([], []);
    const separator = getSeparator();
    const style = separator.style;

    // 4px painted strip (w-1, content-box background); the layout footprint
    // is the slim gutter itself — padding minus the cancelling margins.
    expect(separator.className).toMatch(/\bw-1\b/);
    expect(style.boxSizing).toBe("content-box");
    expect(style.backgroundClip).toBe("content-box");
    const footprint =
      4 +
      parseFloat(style.paddingLeft) +
      parseFloat(style.paddingRight) +
      parseFloat(style.marginLeft) +
      parseFloat(style.marginRight);
    expect(footprint).toBeLessThanOrEqual(8);
    expect(footprint).toBeGreaterThan(0);
  });
});

describe("CommentsPanel Address All", () => {
  function renderAddressPanel(
    comments: Comment[],
    addressCount?: number,
    addressFileCount?: number,
    onAddressAll = vi.fn(),
  ) {
    return render(
      <CommentsPanel
        comments={comments}
        addressedComments={[]}
        activeSelection={null}
        onAddComment={vi.fn()}
        onAddressAll={onAddressAll}
        onEditComment={vi.fn()}
        onDeleteComment={vi.fn()}
        onClickComment={vi.fn()}
        canAddress
        addressCount={addressCount}
        addressFileCount={addressFileCount}
        addressPending={false}
      />,
    );
  }

  it.each([
    ["drafts only in other files", [], 2, "Address All (2)", true],
    ["this file's and other files' drafts", [makeComment("c1")], 3, "Address All (3)", true],
    ["this file's drafts by default", [makeComment("c1")], undefined, "Address All1", true],
    ["no drafts anywhere", [], 0, "Address All", false],
  ])(
    "enables and labels the button from the session count with %s",
    (_label, comments, count, label, enabled) => {
      const onAddressAll = vi.fn();
      renderAddressPanel(comments, count, undefined, onAddressAll);

      const button = screen.getByRole("button", { name: /^Address All/i });
      fireEvent.click(button);
      expect(button).toHaveProperty("disabled", !enabled);
      expect(onAddressAll).toHaveBeenCalledTimes(enabled ? 1 : 0);
      expect(button.textContent).toBe(label);
    },
  );

  // Focus opens the tooltip without the hover delay.
  it.each([
    ["this file and another", [makeComment("c1")], 3, 2, "Sends 3 draft comments from 2 files"],
    ["one other file", [], 1, 1, "Sends 1 draft comment from 1 file"],
  ])("explains the send scope with drafts in %s", (_label, comments, count, fileCount, tooltip) => {
    renderAddressPanel(comments, count, fileCount);

    act(() => screen.getByRole("button", { name: `Address All (${count})` }).focus());
    expect(screen.getByRole("tooltip")).toHaveTextContent(tooltip);
  });

  it("shows no scope tooltip when every draft is in the open file", () => {
    renderAddressPanel([makeComment("c1"), makeComment("c2")], 2, 1);

    act(() => screen.getByRole("button", { name: /^Address All/ }).focus());
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
