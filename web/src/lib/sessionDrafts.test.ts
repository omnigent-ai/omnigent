import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "@testing-library/react";
import { serializeReplyDraft, type StoredReplyDraft } from "./replyDraft";
import type * as StoredAttachments from "./storedAttachments";

const key = "omnigent.sessionDrafts";

/** Hold the next page's load of its drafts' saved attachments until the returned call. */
function holdAttachmentLoad(): () => void {
  let release!: () => void;
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  vi.doMock("./storedAttachments", async (importOriginal) => {
    const actual = await importOriginal<typeof StoredAttachments>();
    return {
      ...actual,
      loadAttachments: async (ids: readonly string[]) => {
        await released;
        return actual.loadAttachments(ids);
      },
    };
  });
  return release;
}

/** A draft with an attachment, saved by this page for the next. Returns the record's file ids. */
async function saveDraftWithAttachment(conversationId: string): Promise<string[]> {
  const { setSessionDraft } = await import("./sessionDrafts");
  const { savedAttachmentsSettled } = await import("./storedAttachments");
  const file = new File(["data"], "notes.txt", { type: "text/plain" });
  setSessionDraft(conversationId, { text: "look at this", files: [file] });
  await savedAttachmentsSettled();
  return JSON.parse(sessionStorage.getItem(key)!)[conversationId].fileIds;
}

const fileNames = (files: readonly File[] | undefined) => files?.map((file) => file.name);

describe("session drafts", () => {
  beforeEach(() => {
    vi.resetModules();
    sessionStorage.clear();
  });
  afterEach(() => {
    sessionStorage.clear();
    vi.restoreAllMocks();
    vi.doUnmock("./storedAttachments");
    vi.unstubAllGlobals();
  });
  afterEach(cleanup);

  it("loads legacy string drafts as plain text without inferring cards", async () => {
    const text = "\nintro\n> quote\nlazy continuation\n\n";
    sessionStorage.setItem(key, JSON.stringify({ conversation: text }));
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")).toEqual({ text, files: [] });
  });

  it("persists explicit cards and authored Markdown across a reload", async () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Notes:\n> authored\ncontinued\n\n\n", text: "Reply selection" }],
      text: "~~~markdown\n> example\n",
    };
    const text = serializeReplyDraft(replyDraft);
    const file = new File(["data"], "notes.txt", { type: "text/plain" });
    const { getSessionDraft, setSessionDraft } = await import("./sessionDrafts");
    const { savedAttachmentsSettled } = await import("./storedAttachments");
    setSessionDraft("conversation", { text, replyDraft, files: [file] });
    expect(getSessionDraft("conversation")?.files).toEqual([file]);
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text, replyDraft, fileIds: [expect.any(String)] },
    });
    await savedAttachmentsSettled();

    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.hasSessionDraft("conversation")).toBe(true);
    expect(reloaded.getSessionDraft("another")).toBeUndefined();
    await reloaded.sessionDraftFilesLoaded();
    const draft = reloaded.getSessionDraft("conversation");
    expect(draft).toEqual({ text, replyDraft, files: [expect.any(File)] });
    expect([draft!.files[0]!.name, draft!.files[0]!.type, await draft!.files[0]!.text()]).toEqual([
      "notes.txt",
      "text/plain",
      "data",
    ]);
  });

  it("stops naming a draft's attachments once it no longer holds them", async () => {
    const { setSessionDraft } = await import("./sessionDrafts");
    const file = new File(["data"], "notes.txt", { type: "text/plain" });
    setSessionDraft("conversation", { text: "look at this", files: [file] });
    expect(JSON.parse(sessionStorage.getItem(key)!).conversation.fileIds).toHaveLength(1);

    setSessionDraft("conversation", { text: "look at this", files: [] });

    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({ conversation: "look at this" });
    // The save it started shares the database with later tests.
    await (await import("./storedAttachments")).savedAttachmentsSettled();
  });

  it("brings files a restore couldn't read into the draft on a later page", async () => {
    const [savedId] = await saveDraftWithAttachment("elsewhere");
    sessionStorage.removeItem(key);

    vi.resetModules();
    const unreadable = await import("./sessionDrafts");
    unreadable.keepUnloadedDraftFiles("conversation", [savedId!]);
    expect(unreadable.getSessionDraft("conversation")).toEqual({ text: "", files: [] });
    expect(unreadable.hasSessionDraft("conversation")).toBe(true);
    // The composer takes the restored text; the draft still names the files.
    unreadable.setSessionDraft("conversation", { text: "look at this", files: [] });
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text: "look at this", fileIds: [savedId] },
    });

    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    await reloaded.sessionDraftFilesLoaded();
    expect(reloaded.getSessionDraft("conversation")?.text).toBe("look at this");
    expect(fileNames(reloaded.getSessionDraft("conversation")?.files)).toEqual(["notes.txt"]);
  });

  it("keeps an image-only draft across a reload", async () => {
    const { setSessionDraft, savedAttachmentsSettled } = {
      ...(await import("./sessionDrafts")),
      ...(await import("./storedAttachments")),
    };
    const screenshot = new File(["png"], "screenshot.png", { type: "image/png" });
    setSessionDraft("conversation", { text: "", files: [screenshot] });
    await savedAttachmentsSettled();

    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    await reloaded.sessionDraftFilesLoaded();
    expect(reloaded.getSessionDraft("conversation")?.text).toBe("");
    expect(fileNames(reloaded.getSessionDraft("conversation")?.files)).toEqual(["screenshot.png"]);
    expect(reloaded.hasSessionDraft("conversation")).toBe(true);
  });

  it("adds saved attachments to a draft that took others before they loaded", async () => {
    const drafts = await import("./sessionDrafts");
    const { savedAttachmentsSettled } = await import("./storedAttachments");
    const saved = new File(["data"], "notes.txt", { type: "text/plain" });
    drafts.setSessionDraft("conversation", { text: "look at this", files: [saved] });
    await savedAttachmentsSettled();

    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    const restored = new File(["png"], "screenshot.png", { type: "image/png" });
    reloaded.setSessionDraft("conversation", { text: "look at this", files: [restored] });
    await reloaded.sessionDraftFilesLoaded();

    expect(reloaded.getSessionDraft("conversation")?.files.map((file) => file.name)).toEqual([
      "screenshot.png",
      "notes.txt",
    ]);
  });

  it("doesn't give a draft sent while its attachments load to the one typed next", async () => {
    await saveDraftWithAttachment("conversation");

    vi.resetModules();
    const release = holdAttachmentLoad();
    const reloaded = await import("./sessionDrafts");
    // What the composer does on send: let go of what is still loading, then empty the draft.
    reloaded.discardUnloadedDraftFiles("conversation");
    reloaded.setSessionDraft("conversation", { text: "", files: [] });
    reloaded.setSessionDraft("conversation", { text: "something else", files: [] });
    release();
    await reloaded.sessionDraftFilesLoaded();

    expect(reloaded.getSessionDraft("conversation")).toEqual({ text: "something else", files: [] });
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({ conversation: "something else" });
  });

  it("leaves files a sent message couldn't read for a later page's draft, not the next message here", async () => {
    const fileIds = await saveDraftWithAttachment("conversation");

    vi.resetModules();
    const release = holdAttachmentLoad();
    const page = await import("./sessionDrafts");
    expect(page.hasUnloadedDraftFiles("conversation")).toBe(true);
    // The message went with its caption alone.
    page.deferUnloadedDraftFiles("conversation");
    page.setSessionDraft("conversation", { text: "", files: [] });
    expect(page.hasUnloadedDraftFiles("conversation")).toBe(false);
    page.setSessionDraft("conversation", { text: "next question", files: [] });
    release();
    await page.sessionDraftFilesLoaded();
    expect(page.getSessionDraft("conversation")).toEqual({ text: "next question", files: [] });
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text: "next question", fileIds },
    });

    vi.resetModules();
    const later = await import("./sessionDrafts");
    await later.sessionDraftFilesLoaded();
    expect(fileNames(later.getSessionDraft("conversation")?.files)).toEqual(["notes.txt"]);
  });

  it("keeps a draft's loading attachments when its text is deleted", async () => {
    const fileIds = await saveDraftWithAttachment("conversation");

    vi.resetModules();
    const release = holdAttachmentLoad();
    const reloaded = await import("./sessionDrafts");
    reloaded.setSessionDraft("conversation", { text: "", files: [] });
    expect(reloaded.hasSessionDraft("conversation")).toBe(true);
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text: "", fileIds },
    });
    release();
    await reloaded.sessionDraftFilesLoaded();

    expect(fileNames(reloaded.getSessionDraft("conversation")?.files)).toEqual(["notes.txt"]);
    expect(reloaded.getSessionDraft("conversation")?.text).toBe("");
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text: "", fileIds },
    });
  });

  it("moves a draft's loading attachments with it when its session gets its real id", async () => {
    const fileIds = await saveDraftWithAttachment("temp_conversation");

    vi.resetModules();
    const release = holdAttachmentLoad();
    const reloaded = await import("./sessionDrafts");
    reloaded.promoteSessionDraft("temp_conversation", "conversation");
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text: "look at this", fileIds },
    });
    release();
    await reloaded.sessionDraftFilesLoaded();

    expect(fileNames(reloaded.getSessionDraft("conversation")?.files)).toEqual(["notes.txt"]);
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: { text: "look at this", fileIds },
    });
  });

  it("keeps a draft's attachments it couldn't read, with any attached after, for the next page", async () => {
    const [savedId] = await saveDraftWithAttachment("conversation");

    // This page can't read storage when it loads.
    vi.resetModules();
    vi.stubGlobal("indexedDB", undefined);
    const failed = await import("./sessionDrafts");
    await failed.sessionDraftFilesLoaded();
    expect(failed.getSessionDraft("conversation")).toEqual({ text: "look at this", files: [] });
    vi.unstubAllGlobals();
    const screenshot = new File(["png"], "screenshot.png", { type: "image/png" });
    failed.setSessionDraft("conversation", { text: "look at this", files: [screenshot] });
    const { fileIds } = JSON.parse(sessionStorage.getItem(key)!).conversation;
    expect(fileIds).toEqual([savedId, expect.any(String)]);
    await (await import("./storedAttachments")).savedAttachmentsSettled();

    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    await reloaded.sessionDraftFilesLoaded();
    expect(fileNames(reloaded.getSessionDraft("conversation")?.files)).toEqual([
      "notes.txt",
      "screenshot.png",
    ]);
  });

  it("leaves a duplicated tab's attachments to it", async () => {
    await saveDraftWithAttachment("conversation");
    const copied = sessionStorage.getItem(key)!;

    // A duplicate starts with a copy of the tab's sessionStorage, naming the same files.
    vi.resetModules();
    const duplicate = await import("./sessionDrafts");
    await duplicate.sessionDraftFilesLoaded();
    expect(fileNames(duplicate.getSessionDraft("conversation")?.files)).toEqual(["notes.txt"]);
    const screenshot = new File(["png"], "screenshot.png", { type: "image/png" });
    duplicate.setSessionDraft("conversation", { text: "look at this", files: [screenshot] });
    duplicate.setSessionDraft("conversation", { text: "", files: [] });
    await (await import("./storedAttachments")).savedAttachmentsSettled();

    // The original tab reloads with its own copy.
    sessionStorage.setItem(key, copied);
    vi.resetModules();
    const original = await import("./sessionDrafts");
    await original.sessionDraftFilesLoaded();
    expect(fileNames(original.getSessionDraft("conversation")?.files)).toEqual(["notes.txt"]);
  });

  it("persists @-tagged files and sessions across a reload, dropping invalid entries", async () => {
    const text = "Ask @Alpha planning about @src/a.ts";
    const mentions = {
      files: [{ path: "src/a.ts", isDir: false, token: "@src/a.ts" }],
      sessions: [
        { id: "s_alpha", title: "Alpha planning", isSubagent: false, token: "@Alpha planning" },
      ],
    };
    const { setSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text, files: [], mentions });
    const stored = JSON.parse(sessionStorage.getItem(key)!);
    expect(stored).toEqual({ conversation: { text, mentions } });

    stored.conversation.mentions.sessions.push({ id: 7 });
    sessionStorage.setItem(key, JSON.stringify(stored));
    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")).toEqual({ text, files: [], mentions });
  });

  it("restores comment-only drafts after reload and discards invalid or cross-session context", async () => {
    const comment = {
      id: "review",
      conversation_id: "conversation",
      path: "file.ts",
      body: "Check this",
      status: "draft",
      start_index: 0,
      end_index: 0,
      created_at: 1,
      updated_at: 1,
      created_by: null,
      anchor_content: null,
      anchor_metadata: {
        pr_url: "https://github.com/acme/app/pull/1",
        side: "LEFT",
        line: 12,
        start_line: null,
        head_sha: "a".repeat(40),
        base_sha: "b".repeat(40),
      },
    };
    sessionStorage.setItem(
      key,
      JSON.stringify({
        conversation: {
          text: "",
          reviewComments: [
            comment,
            null,
            { ...comment, conversation_id: "other" },
            { ...comment, anchor_metadata: {} },
          ],
        },
      }),
    );
    const drafts = await import("./sessionDrafts");
    expect(drafts.hasSessionDraft("conversation")).toBe(true);
    expect(drafts.getSessionDraft("conversation")?.reviewComments).toEqual([comment]);
    drafts.setSessionDraft("conversation", { text: "", files: [] });
    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")?.reviewComments).toEqual([comment]);
    const mentions = {
      files: [{ path: "file.ts", isDir: false, token: "@file.ts" }],
      sessions: [],
    };
    reloaded.setSessionDraft("conversation", { text: "Check @file.ts", files: [], mentions });
    vi.resetModules();
    const withMentions = await import("./sessionDrafts");
    expect(withMentions.getSessionDraft("conversation")).toEqual({
      text: "Check @file.ts",
      files: [],
      mentions,
      reviewComments: [comment],
    });
    withMentions.clearSessionDrafts();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("preserves fallback text when stored metadata is invalid or unsupported", async () => {
    const text = "> authored\ncontinued\n";
    sessionStorage.setItem(
      key,
      JSON.stringify({
        invalid: { text, replyDraft: { version: 1, quotes: [null], text: "" } },
        newer: { text, replyDraft: { version: 2, quotes: [], text: "" } },
        notText: { text: 42 },
        nullEntry: null,
      }),
    );
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("invalid")).toEqual({ text, files: [] });
    expect(getSessionDraft("newer")).toEqual({ text, files: [] });
    expect(getSessionDraft("notText")).toBeUndefined();
    expect(getSessionDraft("nullEntry")).toBeUndefined();
  });

  it.each(["not json", "null", "[]", "42"])("ignores an invalid storage root: %s", async (raw) => {
    sessionStorage.setItem(key, raw);
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")).toBeUndefined();
  });

  it("keeps plain drafts backwards-compatible and removes empty drafts", async () => {
    const { setSessionDraft, hasSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text: "> typed\ncontinued\n", files: [] });
    expect(JSON.parse(sessionStorage.getItem(key)!)).toEqual({
      conversation: "> typed\ncontinued\n",
    });
    setSessionDraft("conversation", { text: "", files: [] });
    expect(hasSessionDraft("conversation")).toBe(false);
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("remembers a draft was written even after it is emptied", async () => {
    const { clearSessionDrafts, sessionDraftRevision, sessionDraftWasWritten, setSessionDraft } =
      await import("./sessionDrafts");
    expect(sessionDraftWasWritten("conversation")).toBe(false);
    setSessionDraft("conversation", { text: "typed", files: [] });
    setSessionDraft("conversation", { text: "", files: [] });
    expect(sessionDraftWasWritten("conversation")).toBe(true);
    expect(sessionDraftRevision("conversation")).toBe(2);
    expect(sessionDraftWasWritten("other")).toBe(false);
    clearSessionDrafts();
    expect(sessionDraftWasWritten("conversation")).toBe(false);
    expect(sessionDraftRevision("conversation")).toBe(0);
  });

  it("recovers a failed temporary draft and ignores its late cleanup write", async () => {
    const { getSessionDraft, recoverFailedSessionDraft, setSessionDraft } =
      await import("./sessionDrafts");
    const originalFile = new File(["initial"], "initial.txt");
    const followUpFile = new File(["follow-up"], "follow-up.txt");
    const temporaryDraft = {
      text: "follow-up typed during startup",
      files: [followUpFile],
    };
    setSessionDraft("temp:failed", temporaryDraft);

    expect(
      recoverFailedSessionDraft(
        { message: "original create prompt", files: [originalFile], project: "docs" },
        "temp:failed",
      ),
    ).toEqual({
      message: "original create prompt\n\nfollow-up typed during startup",
      files: [originalFile, followUpFile],
      project: "docs",
    });
    expect(getSessionDraft("temp:failed")).toBeUndefined();

    setSessionDraft("temp:failed", temporaryDraft);
    expect(getSessionDraft("temp:failed")).toBeUndefined();
    expect(sessionStorage.getItem(key)).toBeNull();

    // A file name both drafts use is kept once per file, in order, as each draft gave it.
    setSessionDraft("temp:repeat", { text: "look", files: [new File(["b"], "a.png")] });
    const repeated = recoverFailedSessionDraft(
      { message: "use", files: [new File(["a"], "a.png")] },
      "temp:repeat",
    );
    expect(repeated.files.map((file) => file.name)).toEqual(["a.png", "a.png"]);
    expect(repeated.message).toBe("use\n\nlook");
  });

  it("keeps each recovered tag on its own target when both drafts used the same token", async () => {
    const { recoverFailedSessionDraft, setSessionDraft } = await import("./sessionDrafts");
    const { composerInlineMentions, expandMentionTokens } = await import("./composerMentions");
    // Two different sessions titled "Plan", tagged in the launcher and in the
    // temporary session; each composer gave its tag the plain "@Plan" token.
    const planA = { id: "s_aaaaaaaa", title: "Plan", isSubagent: false, token: "@Plan" };
    const planB = { id: "s_bbbbbbbb", title: "Plan", isSubagent: false, token: "@Plan" };
    setSessionDraft("temp:clash", {
      text: "and also @Plan",
      files: [],
      mentions: { files: [], sessions: [planB] },
    });

    const recovered = recoverFailedSessionDraft(
      { message: "read @Plan", files: [], mentions: { files: [], sessions: [planA] } },
      "temp:clash",
    );

    const inline = composerInlineMentions(recovered.mentions!, "claude-native");
    const sent = expandMentionTokens(recovered.message, inline);
    expect(sent).toBe(
      'read [Session: "Plan" id=s_aaaaaaaa subagent=no]\n\n' +
        'and also [Session: "Plan" id=s_bbbbbbbb subagent=no]',
    );
    // A workspace tag keeps its own marker beside a tray file that repeats its name.
    setSessionDraft("temp:file", {
      text: "Open @README.md",
      files: [new File(["b"], "README.md")],
      mentions: { files: [{ token: "@README.md", path: "README.md", isDir: false }], sessions: [] },
    });
    const withFile = recoverFailedSessionDraft(
      { message: "", files: [new File(["a"], "README.md")], mentions: { files: [], sessions: [] } },
      "temp:file",
    );
    const fileExpanded = expandMentionTokens(
      withFile.message,
      composerInlineMentions(withFile.mentions!, null),
    );
    expect(fileExpanded).toBe("Open [Attached: README.md]");
  });

  it("re-renders useSessionDraftIds only when the set of draft ids changes", async () => {
    const { setSessionDraft, useSessionDraftIds } = await import("./sessionDrafts");
    let renders = 0;
    const { result } = renderHook(() => {
      renders += 1;
      return useSessionDraftIds();
    });
    expect(result.current).toBe("");

    act(() => setSessionDraft("a", { text: "hi", files: [] }));
    expect(result.current).toBe("a");
    const afterAdd = renders;

    // Editing an existing draft's text leaves the id set unchanged, so no re-render.
    act(() => setSessionDraft("a", { text: "hello again", files: [] }));
    expect(renders).toBe(afterAdd);

    act(() => setSessionDraft("a", { text: "", files: [] }));
    expect(result.current).toBe("");
  });

  it("returns an empty snapshot without subscribing when disabled", async () => {
    const { setSessionDraft, useSessionDraftIds } = await import("./sessionDrafts");
    let renders = 0;
    const { result } = renderHook(() => {
      renders += 1;
      return useSessionDraftIds(false);
    });
    const before = renders;

    act(() => setSessionDraft("a", { text: "hi", files: [] }));
    expect(result.current).toBe("");
    expect(renders).toBe(before);
  });
});
