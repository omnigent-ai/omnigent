import { act, renderHook } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type {
  ComposerInputEvent,
  ComposerKeyboardEvent,
  ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import {
  createFakeComposerSurface,
  type FakeComposerSurface,
} from "@/components/composer/engine/testing/fakeComposerSurface";
import {
  clearSessionDrafts,
  getSessionDraft,
  setSessionDraft,
  setSessionMentions,
} from "@/lib/sessionDrafts";
import {
  SESSION_MENTION_CAP,
  composerInlineMentions,
  expandMentionTokens,
  sessionMentionMarker,
  type MentionState,
  type SessionMention,
  type TaggedMentions,
} from "@/lib/composerMentions";
import { useMentionBrowser, type MentionBrowserParams } from "./useMentionBrowser";
import { readMentionClipboard } from "@/lib/composerMentionClipboard";
import {
  copiedMentionMarkers,
  rememberCopiedMentionMarkers,
  resetCopiedMentionMarkersForTests,
} from "@/lib/copiedMentionMarkers";

const childId = "conv_hook_child";
const readme = { path: "readme.md", isDir: false, token: "@readme.md" };
const fixSession = { id: "sess_fix", title: "Fix CI", isSubagent: false, token: "@Fix CI" };
const otherSession = { id: "sess_other", title: "Other", isSubagent: false, token: "@Other" };
const NO_TAGS: TaggedMentions = { files: [], sessions: [] };

/** The hook with its tags written to the session draft, wired as a grid cell wires them. */
function renderTaggedBrowser() {
  return renderHook(() => {
    const textareaRef = useRef<HTMLTextAreaElement>(null);
    const draft = getSessionDraft(childId);
    return useMentionBrowser({
      mention: null,
      setMention: () => {},
      mentionEntries: [],
      text: draft?.text ?? "",
      setText: () => {},
      textareaRef,
      tags: {
        mentions: draft?.mentions ?? NO_TAGS,
        updateMentions: (update) =>
          setSessionMentions(childId, update(getSessionDraft(childId)?.mentions ?? NO_TAGS)),
      },
    });
  });
}

describe("useMentionBrowser with tags held by a session draft", () => {
  beforeEach(() => {
    setSessionDraft(childId, {
      text: "@readme.md @Fix CI ",
      files: [],
      mentions: { files: [readme], sessions: [fixSession] },
    });
  });
  afterEach(() => clearSessionDrafts());

  it("applies two tag writes in one event to the latest draft, not the rendered one", () => {
    const { result } = renderTaggedBrowser();

    act(() => {
      result.current.setMentionedItems([]);
      result.current.setMentionedSessions([]);
    });

    expect(getSessionDraft(childId)?.mentions).toBeUndefined();
  });

  it("gives each functional update the latest tags, so each keeps the other collection", () => {
    const { result } = renderTaggedBrowser();

    act(() => {
      result.current.setMentionedItems((previous) =>
        previous.filter((item) => item.path !== readme.path),
      );
      result.current.setMentionedSessions((previous) => [...previous, otherSession]);
    });

    expect(getSessionDraft(childId)?.mentions).toEqual({
      files: [],
      sessions: [fixSession, otherSession],
    });
  });
});

// Without `input`, edits go through `setText`, as for an input that isn't on screen.
function renderBrowser(input: ComposerTextTarget | null = null) {
  return renderHook(() => {
    const [text, setText] = useState(input?.value ?? "");
    // A reply quote's text, which ChatPage passes alongside the tail as a draft segment.
    const [quote, setQuote] = useState("");
    const [mention, setMention] = useState<MentionState | null>(null);
    const browser = useMentionBrowser({
      mention,
      setMention,
      mentionEntries: [],
      text,
      setText,
      textareaRef: { current: input },
      segments: [text, quote],
    });
    return { text, setText, setQuote, mention, setMention, browser };
  });
}

type Rendered = ReturnType<typeof renderBrowser>["result"];

const reviewSubagent: SessionMention = { id: "sub_review", title: "Review", isSubagent: true };

// One stable fake input per name, as a mounted composer input is the same object across events.
const fakeInputs = new WeakMap<Rendered, Map<string, { value: string }>>();

function fakeInput(result: Rendered, name: string): { value: string } {
  const inputs = fakeInputs.get(result) ?? new Map<string, { value: string }>();
  fakeInputs.set(result, inputs);
  let input = inputs.get(name);
  if (!input) {
    input = { value: "" };
    inputs.set(name, input);
  }
  return input;
}

/**
 * A change in input `name` ("tail" or a reply quote), as the composer's onChange reports it.
 * `historyDirection` is the undo or redo that made it, or `null` for an ordinary edit.
 */
function change(
  result: Rendered,
  value: string,
  historyDirection: "undo" | "redo" | null,
  name = "tail",
) {
  const input = fakeInput(result, name);
  input.value = value;
  const event: ComposerInputEvent = {
    currentTarget: input as unknown as ComposerTextTarget,
    historyDirection: historyDirection ?? undefined,
  };
  act(() => {
    if (name === "tail") result.current.setText(value);
    else result.current.setQuote(value);
    result.current.browser.noteTextChange(event);
  });
}

/** Type "@rea" after "Read " and pick readme.md; its input reports the completed edit. */
function tagReadme(result: Rendered) {
  change(result, "Read @rea", null);
  act(() => result.current.setMention({ query: "rea", start: 5, end: 9 }));
  act(() => result.current.browser.attachMention("readme.md", false));
  change(result, "Read @readme.md ", null);
}

/** Type `typed`, whose "@" query picks `session`; returns the session's token. */
function tagSession(result: Rendered, session: SessionMention, typed: string): string {
  const start = typed.indexOf("@");
  change(result, typed, null);
  act(() => result.current.setMention({ query: typed.slice(start + 1), start, end: typed.length }));
  act(() => result.current.browser.attachSession(session));
  const token = result.current.browser.mentionTokens.at(-1)!;
  change(result, `${typed.slice(0, start)}${token} `, null);
  return token;
}

describe("useMentionBrowser released tags", () => {
  it("restores a deleted file tag when an undo brings its token back", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    expect(result.current.browser.mentionTokens).toEqual([]);

    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
    expect(result.current.browser.mentionedItems).toEqual([
      { path: "readme.md", isDir: false, token: "@readme.md" },
    ]);
  });

  it("restores a completion's tag when a redo replays it after its undo removed the tag", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read @rea", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);

    change(result, "Read @readme.md ", "redo");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
    expect(result.current.browser.mentionedItems).toEqual([
      { path: "readme.md", isDir: false, token: "@readme.md" },
    ]);
  });

  it("keeps a token pasted into another input literal through its undo and redo", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    change(result, "@readme.md", null, "quote");

    change(result, "", "undo", "quote");
    change(result, "@readme.md", "redo", "quote");
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("keeps a token pasted over a stale baseline literal through its undo and redo", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    // A reply quote takes the tail's text through controlled state, with no change event.
    act(() => {
      result.current.setQuote("Read @readme.md ");
      result.current.setText("");
    });
    change(result, "Read  ", null, "quote");
    change(result, "@readme.md", null);

    change(result, "", "undo");
    change(result, "@readme.md", "redo");
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("compares a quote's undo with that quote's own text, not the tail's", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    // The token retyped by hand in a quote stays literal text.
    change(result, "y @readme.md", null, "quote");
    change(result, "Read  x", null);
    // An undo in the quote that only removes "y " brings no token back.
    change(result, "@readme.md", "undo", "quote");
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("reclaims a token removed from a reply quote in that quote, not by an undo in the tail", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    // The quote holds a copy of the token, so deleting the tail's pill releases nothing.
    change(result, "Ref @readme.md ", null, "quote");
    change(result, "Read ", null);
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);

    change(result, "Ref ", null, "quote");
    expect(result.current.browser.mentionTokens).toEqual([]);
    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);

    change(result, "Ref @readme.md ", "undo", "quote");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
  });

  it("keeps a quote's restore point when another input's edit happens to land on its text", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Ref @readme.md ", null, "quote");
    change(result, "Read ", null);
    change(result, "Ref ", null, "quote");
    // An ordinary edit in the tail that matches the quote's pre-deletion text.
    change(result, "Ref @readme.md ", null);

    change(result, "Ref @readme.md ", "undo", "quote");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
  });

  it("restores a deleted file with its identity when undo walks past a disambiguated completion", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read ", null);
    change(result, "Read @read", null);
    const readmeSession = { id: "sess_readme", title: "readme.md", isSubagent: false };
    act(() => result.current.setMention({ query: "read", start: 5, end: 10 }));
    act(() => result.current.browser.attachSession(readmeSession));
    change(result, "Read @readme.md (sess_r) ", null);
    expect(result.current.browser.mentionedItems).toEqual([]);
    expect(result.current.browser.mentionedSessions).toEqual([
      { ...readmeSession, token: "@readme.md (sess_r)" },
    ]);

    // Undo the completion, the typing, then the original deletion, one edit at a time.
    change(result, "Read @read", "undo");
    expect(result.current.browser.mentionedSessions).toEqual([]);
    change(result, "Read ", "undo");
    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
    expect(result.current.browser.mentionedItems).toEqual([
      { path: "readme.md", isDir: false, token: "@readme.md" },
    ]);
    expect(result.current.browser.mentionedSessions).toEqual([]);
  });

  it("reclaims a deleted file but not older literal text that undo walks back to", () => {
    const { result } = renderBrowser();
    // The token typed literally, then deleted, before any tag exists.
    change(result, "@readme.md ", null);
    change(result, "", null);
    tagReadme(result);
    change(result, "Read ", null);

    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
    change(result, "Read @rea", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);
    change(result, "", "undo");
    change(result, "@readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);
    expect(result.current.browser.mentionedItems).toEqual([]);

    // Identical full text in two history occurrences: the literal deletion, and the completion's undo.
    const { result: identical } = renderBrowser();
    change(identical, "Read @readme.md ", null);
    change(identical, "", null);
    tagReadme(identical);
    change(identical, "Read @rea", "undo");
    change(identical, "", "undo");
    change(identical, "Read @readme.md ", "undo");
    expect(identical.current.browser.mentionTokens).toEqual([]);
    expect(identical.current.browser.mentionedItems).toEqual([]);
  });

  it("keeps a token pasted back to the text before its deletion literal through undo and redo", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read ", null);
    change(result, "Read @readme.md ", null);

    change(result, "Read ", "undo");
    change(result, "Read @readme.md ", "redo");
    expect(result.current.browser.mentionTokens).toEqual([]);
    expect(result.current.browser.mentionedItems).toEqual([]);
  });

  it("records no restore point for a token removed by a controlled replacement", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    act(() => result.current.setText("Read "));
    expect(result.current.browser.mentionTokens).toEqual([]);

    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);
    expect(result.current.browser.mentionedItems).toEqual([]);
  });

  it.each([
    {
      kind: "session",
      session: { id: "sess_fix", title: "Fix CI", isSubagent: false },
      typed: "Ask @Fi",
    },
    { kind: "subagent", session: reviewSubagent, typed: "Ask @Re" },
  ])("restores a deleted $kind tag when an undo brings its token back", ({ session, typed }) => {
    const { result } = renderBrowser();
    const token = tagSession(result, session, typed);
    expect(result.current.browser.mentionTokens).toEqual([token]);
    change(result, "Ask  ", null);
    expect(result.current.browser.mentionTokens).toEqual([]);

    change(result, `Ask ${token} `, "undo");
    expect(result.current.browser.mentionTokens).toEqual([token]);
    expect(result.current.browser.mentionedSessions).toEqual([{ ...session, token }]);
  });

  it("keeps a released file's token reserved, so a new same-token target gets another", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);

    // A session titled "readme.md" naturally takes the released token "@readme.md".
    const readmeSession = { id: "sess_readme", title: "readme.md", isSubagent: false };
    change(result, "Read  @read", null);
    act(() => result.current.setMention({ query: "read", start: 6, end: 11 }));
    act(() => result.current.browser.attachSession(readmeSession));
    change(result, "Read  @readme.md (sess_r) ", null);
    expect(result.current.browser.mentionedItems).toEqual([]);
    expect(result.current.browser.mentionedSessions).toEqual([
      { ...readmeSession, token: "@readme.md (sess_r)" },
    ]);

    // Undo the completion, the typing, then the original deletion, one edit at a time.
    change(result, "Read  @read", "undo");
    change(result, "Read  ", "undo");
    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md"]);
    expect(result.current.browser.mentionedItems).toEqual([
      { path: "readme.md", isDir: false, token: "@readme.md" },
    ]);
    expect(result.current.browser.mentionedSessions).toEqual([]);
  });

  it("keeps a pasted-back released token reserved, so an undo can't restore another target", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    // The released token pasted back by hand: it's literal now, and its tag is given up.
    change(result, "Read @readme.md ", null);

    // A session titled "readme.md" still can't take that spelling.
    const readmeSession = { id: "sess_readme", title: "readme.md", isSubagent: false };
    change(result, "Read @readme.md @read", null);
    act(() => result.current.setMention({ query: "read", start: 16, end: 21 }));
    act(() => result.current.browser.attachSession(readmeSession));
    change(result, "Read @readme.md @readme.md (sess_r) ", null);
    expect(result.current.browser.mentionedSessions).toEqual([
      { ...readmeSession, token: "@readme.md (sess_r)" },
    ]);

    // Undo back past the completion, the paste and the deletion: the original stays literal.
    change(result, "Read @readme.md @read", "undo");
    change(result, "Read @readme.md ", "undo");
    change(result, "Read  ", "undo");
    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionedItems).toEqual([]);
    expect(result.current.browser.mentionedSessions).toEqual([]);
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("keeps a deleted tag's token as literal text when it is typed again", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    change(result, "Read @readme.md ", null);
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("keeps retyped literal text literal when an undo or redo changes something else", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    change(result, "Literal @readme.md ", null);
    change(result, "Literal @readme.md x", null);

    change(result, "Literal @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);
    change(result, "Literal @readme.md x", "redo");
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("keeps a retyped token literal when an undo and redo replay that typing", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    change(result, "Read @readme.md ", null);

    change(result, "Read  ", "undo");
    change(result, "Read @readme.md ", "redo");
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("forgets deleted tags on a reset, so an undo in the next draft can't restore them", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    act(() => result.current.browser.resetMentions());

    change(result, "Read @readme.md ", "undo");
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("frees a released token's spelling on a reset, so the next target can take it", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);
    act(() => result.current.browser.resetMentions());

    const readmeSession = { id: "sess_readme", title: "readme.md", isSubagent: false };
    change(result, "Read  @read", null);
    act(() => result.current.setMention({ query: "read", start: 6, end: 11 }));
    act(() => result.current.browser.attachSession(readmeSession));
    expect(result.current.browser.mentionedSessions[0]?.token).toBe("@readme.md");
  });

  it("tags files from outside the menu, reusing a deleted tag's token for the same file", () => {
    const { result } = renderBrowser();
    tagReadme(result);
    change(result, "Read  ", null);

    // The drain appends the tokens to the draft in the same update.
    let tokens: string[] = [];
    act(() => {
      tokens = result.current.browser.tagFiles([
        { path: "readme.md", isDir: false },
        { path: "notes.md", isDir: false },
        { path: "notes.md", isDir: false },
      ]);
      result.current.setText(`Read  ${tokens[0]} ${tokens[1]} `);
    });
    expect(tokens).toEqual(["@readme.md", "@notes.md", "@notes.md"]);
    expect(result.current.browser.mentionTokens).toEqual(["@readme.md", "@notes.md"]);
  });
});

describe("useMentionBrowser edits on a live input", () => {
  const mountedSurfaces: FakeComposerSurface[] = [];
  afterEach(() => {
    for (const surface of mountedSurfaces.splice(0)) {
      surface.unregister();
      surface.element.remove();
    }
  });

  function mountSurface(initial: string, options?: { locked?: boolean }) {
    const surface = createFakeComposerSurface(initial, options);
    mountedSurfaces.push(surface);
    return surface;
  }

  const backspace = (target: ComposerTextTarget): ComposerKeyboardEvent =>
    ({
      key: "Backspace",
      altKey: false,
      metaKey: false,
      ctrlKey: false,
      currentTarget: target,
      preventDefault: () => {},
    }) as unknown as ComposerKeyboardEvent;

  it("leaves the tags and the open menu alone when a locked input refuses the pick", () => {
    const input = mountSurface("Read @rea", { locked: true });
    const { result } = renderBrowser(input);
    act(() => result.current.setMention({ query: "rea", start: 5, end: 9 }));
    act(() => result.current.browser.attachMention("readme.md", false));
    expect(input.value).toBe("Read @rea");
    expect(result.current.mention).toEqual({ query: "rea", start: 5, end: 9 });
    expect(result.current.browser.mentionTokens).toEqual([]);
  });

  it("completes a mention as its own undo step, with the caret after the token and its space", () => {
    const input = mountSurface("Read @rea");
    const { result } = renderBrowser(input);
    act(() => result.current.setMention({ query: "rea", start: 5, end: 9 }));
    act(() => result.current.browser.attachMention("readme.md", false));
    expect(input.inserts).toEqual([{ text: "@readme.md ", start: 5, end: 9, separateUndo: true }]);
    expect(input.selectionStart).toBe("Read @readme.md ".length);
  });

  it("deletes the token in the input's current text, even before the draft re-renders", () => {
    const input = mountSurface("Read @rea");
    const { result } = renderBrowser(input);
    act(() => result.current.setMention({ query: "rea", start: 5, end: 9 }));
    // The input's change event brings its text into the draft, as the composer's onChange does.
    act(() => {
      result.current.browser.attachMention("readme.md", false);
      result.current.setText(input.value);
    });
    // A Backspace deleted the trailing space, and the draft hasn't caught up yet.
    input.value = "Read @readme.md";
    input.setSelectionRange(15, 15);

    act(() => void result.current.browser.handleTokenBackspace(backspace(input)));
    expect(input.value).toBe("Read ");
    expect(input.inserts.at(-1)).toEqual({ text: "", start: 5, end: 15, separateUndo: true });
  });
});

/** The hook on one live input, whose text is the draft. */
function renderOnInput(
  input: FakeComposerSurface,
  options: Pick<
    MentionBrowserParams,
    "fileMentionsEnabled" | "sessionMentionsEnabled" | "hasReplyQuotes" | "initialMentions"
  > = {},
) {
  onTestFinished(() => {
    input.unregister();
    input.element.remove();
  });
  const setMention = vi.fn();
  const hook = renderHook(() =>
    useMentionBrowser({
      mention: null,
      setMention,
      mentionEntries: [],
      text: input.value,
      setText: () => {},
      textareaRef: { current: input },
      segments: [input.value],
      ...options,
    }),
  );
  return { input, setMention, ...hook };
}

describe("pasted chips", () => {
  it("places each pasted file for the tray, named as its chip, and stops at a refused insert", () => {
    const surface = createFakeComposerSurface("");
    const locked = createFakeComposerSurface("", { locked: true });
    onTestFinished(() => {
      for (const input of [surface, locked]) {
        input.unregister();
        input.element.remove();
      }
    });
    const { result } = renderHook(() => {
      const [text, setText] = useState("");
      const [mention, setMention] = useState<MentionState | null>(null);
      return useMentionBrowser({
        mention,
        setMention,
        mentionEntries: [],
        text,
        setText,
        textareaRef: { current: surface },
        segments: [text],
      });
    });
    const shot = new File(["s"], "shot.png", { type: "image/png" });
    const tray = [new File(["t"], "shot.png", { type: "image/png" })];
    let placed: { placed: File[]; refused: File[] } | undefined;
    act(() => void (placed = result.current.attachPastedFiles([shot], surface, tray)));
    expect(placed!.placed.map((file) => file.name)).toEqual(["shot (2).png"]);
    expect(placed!.refused).toEqual([]);
    expect(surface.value).toBe("@shot (2).png ");

    act(() => void (placed = result.current.attachPastedFiles([shot], locked, [])));
    expect(placed).toEqual({ placed: [], refused: [shot] });
  });

  const png = (name: string) => new File([name], name, { type: "image/png" });

  it("keeps the chips placed before an insert is refused, and returns the rest", () => {
    const input = createFakeComposerSurface("");
    const insert = input.insertText.bind(input);
    input.insertText = (...args) => input.inserts.length === 0 && insert(...args);
    const { result } = renderOnInput(input);
    const [a, b, c] = [png("a.png"), png("b.png"), png("c.png")];
    let out: { placed: File[]; refused: File[] } | undefined;
    act(() => void (out = result.current.attachPastedFiles([a, b, c], input, [])));
    expect(out!.placed.map((file) => file.name)).toEqual(["a.png"]);
    expect(out!.refused).toEqual([b, c]);
    expect(result.current.mentionTokens).toEqual(["@a.png"]);
  });

  it("drops a removed file's chips, live or kept for undo, and frees their names", () => {
    const input = createFakeComposerSurface("");
    const { result, rerender } = renderOnInput(input);
    let out: { placed: File[]; refused: File[] } | undefined;
    act(
      () => void (out = result.current.attachPastedFiles([png("a.png"), png("b.png")], input, [])),
    );
    const [a, b] = out!.placed;
    // b's token leaves the text, so its chip is only kept for undo.
    input.value = input.value.replace("@b.png", "");
    rerender();
    expect(result.current.mentionTokens).toEqual(["@a.png"]);
    expect(result.current.ownedChipTokens()).toEqual(["@a.png", "@b.png"]);

    act(() => {
      result.current.dechipFile(b!);
      result.current.dechipFile(a!);
    });
    expect(result.current.mentionedAttachments).toEqual([]);
    expect(result.current.ownedChipTokens()).toEqual([]);
    expect(input.value).toBe("@a.png  ");
  });

  it("drops the chips on a reset, even in the paste's own tick, and leaves the text", () => {
    const input = createFakeComposerSurface("");
    const { result } = renderOnInput(input);
    let out: { placed: File[]; refused: File[] } | undefined;
    // Both run against the same render, as a paste and a reset in one event would.
    act(() => {
      out = result.current.attachPastedFiles([png("a.png")], input, []);
      result.current.resetMentions();
    });
    expect(out!.placed.map((file) => file.name)).toEqual(["a.png"]);
    expect(result.current.mentionedAttachments).toEqual([]);
    expect(result.current.ownedChipTokens()).toEqual([]);
    expect(input.value).toBe("@a.png ");
  });
});

describe("mention clipboard eligibility", () => {
  beforeEach(() => {
    localStorage.clear();
    resetCopiedMentionMarkersForTests();
  });
  const file = { path: "file.txt", isDir: false };
  const session = { id: "session_plan", title: "Plan", isSubagent: false };
  const draft = {
    text: "@file.txt @Plan",
    ranges: [],
    mentions: { files: [file], sessions: [session] },
  };

  it.each([
    [
      "reply quotes",
      { fileMentionsEnabled: true, sessionMentionsEnabled: true, hasReplyQuotes: true },
      undefined,
    ],
    [
      "no-tag surfaces",
      { fileMentionsEnabled: false, sessionMentionsEnabled: false },
      { files: [], sessions: [], attachments: [] },
    ],
  ])("leaves %s to plain paste", (_scenario, options, expectedMentions) => {
    const { input, result } = renderOnInput(createFakeComposerSurface(), options);
    let handled = true;
    act(() => {
      handled = result.current.clipboardMentions.paste(input, draft);
    });
    expect(handled).toBe(false);
    expect(result.current.clipboardMentions.mentions).toEqual(expectedMentions);
    expect(input.value).toBe("");
    expect(result.current.mentionedItems).toEqual([]);
    expect(result.current.mentionedSessions).toEqual([]);
  });

  it("keeps a forged unsupported file label beside an allowed session and closes the menu", () => {
    const { input, result, setMention } = renderOnInput(createFakeComposerSurface(), {
      sessionMentionsEnabled: true,
    });
    const html =
      '<span data-omnigent-token="@fake" data-omnigent-mention="[Attached: real.txt]">@fake</span> <span data-omnigent-token="@Plan" data-omnigent-mention="[Session: &quot;Plan&quot; id=session_plan subagent=no]">@Plan</span>';
    rememberCopiedMentionMarkers(["[Attached: real.txt]", sessionMentionMarker(session)]);
    const parsed = readMentionClipboard("@fake @Plan", html, copiedMentionMarkers())!;
    act(() => {
      result.current.clipboardMentions.paste(input, parsed);
    });
    expect(setMention).toHaveBeenCalledWith(null);
    expect(input.value).toBe("@fake @Plan");
    expect(result.current.mentionedItems).toEqual([]);
    expect(result.current.mentionedSessions.map((item) => item.id)).toEqual([session.id]);
  });

  it.each(["fresh", "released"] as const)(
    "tags a canonical file label, including %s files",
    (state) => {
      const initialMentions = state === "released" ? { files: [file], sessions: [] } : undefined;
      const { input, result, rerender } = renderOnInput(
        createFakeComposerSurface(state === "released" ? "@file.txt" : ""),
        { fileMentionsEnabled: true, initialMentions },
      );
      if (state === "released") {
        input.value = "";
        input.setSelectionRange(0, 0);
        rerender();
        expect(result.current.mentionedItems).toEqual([]);
      }
      const html =
        '<span data-omnigent-token="@fake" data-omnigent-mention="[Attached: file.txt]">@fake</span>';
      rememberCopiedMentionMarkers(["[Attached: file.txt]"]);
      const parsed = readMentionClipboard("@fake", html, copiedMentionMarkers())!;
      act(() => {
        result.current.clipboardMentions.paste(input, parsed);
      });
      expect(input.value).toBe("@file.txt");
      expect(result.current.mentionedItems).toEqual([
        state === "released" ? file : { ...file, token: "@file.txt" },
      ]);
      expect(result.current.mentionTokens).toEqual(["@file.txt"]);
    },
  );

  it("does not let a longer destination token swallow a pasted chip and its following words", () => {
    const first = { id: "sess_x", title: "Plan", isSubagent: false, token: "@Plan" };
    const longer = { id: "sess_y", title: "Plan review", isSubagent: false, token: "@Plan review" };
    const incoming = { id: "sess_z", title: "Plan", isSubagent: false, token: "@Plan" };
    const { input, result } = renderOnInput(createFakeComposerSurface("@Plan @Plan review "), {
      sessionMentionsEnabled: true,
      initialMentions: { files: [], sessions: [first, longer] },
    });
    act(() => {
      result.current.clipboardMentions.paste(input, {
        text: "@Plan review",
        ranges: [{ start: 0, end: 5, token: "@Plan", original: "@Plan" }],
        mentions: { files: [], sessions: [incoming] },
      });
    });
    expect(input.value).toBe("@Plan @Plan review @Plan (sess_z) review");
    const sent = expandMentionTokens(
      input.value,
      composerInlineMentions({ files: [], sessions: result.current.mentionedSessions }, null),
    );
    expect(sent).toContain(`${sessionMentionMarker(incoming)} review`);
    expect(result.current.mentionedSessions.map((item) => item.id)).toEqual([
      "sess_x",
      "sess_y",
      "sess_z",
    ]);
  });

  it("renames only the copied chip, not an identical literal in the pasted text", () => {
    const first = { id: "sess_x", title: "Plan", isSubagent: false, token: "@Plan" };
    const incoming = { id: "sess_z", title: "Plan", isSubagent: false, token: "@Plan" };
    const { input, result } = renderOnInput(createFakeComposerSurface("@Plan "), {
      sessionMentionsEnabled: true,
      initialMentions: { files: [], sessions: [first] },
    });
    act(() => {
      result.current.clipboardMentions.paste(input, {
        text: "@Plan see @Plan",
        ranges: [{ start: 0, end: 5, token: "@Plan", original: "@Plan" }],
        mentions: { files: [], sessions: [incoming] },
      });
    });
    expect(input.value).toBe("@Plan @Plan (sess_z) see @Plan");
    const sent = expandMentionTokens(
      input.value,
      composerInlineMentions({ files: [], sessions: result.current.mentionedSessions }, null),
    );
    expect(sent).toBe(
      `${sessionMentionMarker(first)} ${sessionMentionMarker(incoming)} see ${sessionMentionMarker(first)}`,
    );
  });

  it("does not rename the restored label of an ineligible chip", () => {
    const first = { id: "sess_x", title: "Plan", isSubagent: false, token: "@Plan" };
    const incoming = { id: "sess_z", title: "Plan", isSubagent: false, token: "@Plan" };
    const { input, result } = renderOnInput(createFakeComposerSurface("@Plan "), {
      sessionMentionsEnabled: true,
      initialMentions: { files: [], sessions: [first] },
    });
    act(() => {
      result.current.clipboardMentions.paste(input, {
        text: "@other @Plan",
        ranges: [
          { start: 0, end: 6, token: "@other", original: "@Plan" },
          { start: 7, end: 12, token: "@Plan", original: "@Plan" },
        ],
        mentions: { files: [{ path: "other", isDir: false }], sessions: [incoming] },
      });
    });
    expect(input.value).toBe("@Plan @Plan @Plan (sess_z)");
    expect(result.current.mentionedItems).toEqual([]);
  });

  it("leaves the draft and tags unchanged when the input refuses insertion", () => {
    const { input, result, setMention } = renderOnInput(
      createFakeComposerSurface("", { locked: true }),
      { fileMentionsEnabled: true },
    );
    let handled = true;
    act(() => {
      handled = result.current.clipboardMentions.paste(input, {
        text: "@file.txt",
        ranges: [{ start: 0, end: 9, token: "@file.txt", original: "@file.txt" }],
        mentions: { files: [file], sessions: [] },
      });
    });
    expect(handled).toBe(false);
    expect(input.value).toBe("");
    expect(result.current.mentionedItems).toEqual([]);
    expect(result.current.mentionedSessions).toEqual([]);
    expect(setMention).not.toHaveBeenCalled();
  });

  it("allows more session tags than the menu row cap", () => {
    const sessions = Array.from({ length: SESSION_MENTION_CAP }, (_, index) => ({
      id: `id_${index}`,
      title: `Title${index}`,
      isSubagent: false,
    }));
    const { input, result } = renderOnInput(
      createFakeComposerSurface(sessions.map((item) => `@${item.title}`).join(" ") + " "),
      { sessionMentionsEnabled: true, initialMentions: { files: [], sessions } },
    );
    let handled = false;
    act(() => {
      handled = result.current.clipboardMentions.paste(input, {
        text: "@Plan",
        ranges: [{ start: 0, end: 5, token: "@Plan", original: "@Plan" }],
        mentions: { files: [], sessions: [session] },
      });
    });
    expect(handled).toBe(true);
    expect(result.current.mentionedSessions).toHaveLength(SESSION_MENTION_CAP + 1);
    expect(input.value.endsWith("@Plan")).toBe(true);
  });

  it.each(["active", "released"] as const)(
    "reserves %s attachment tokens for pasted sessions",
    (state) => {
      const { input, result, rerender } = renderOnInput(createFakeComposerSurface(), {
        sessionMentionsEnabled: true,
      });
      act(() => {
        result.current.attachPastedFiles([new File([""], "Plan")], input, []);
      });
      if (state === "released") {
        input.value = "";
        input.setSelectionRange(0, 0);
        rerender();
      }
      act(() => {
        result.current.clipboardMentions.paste(input, {
          text: "@Plan",
          ranges: [{ start: 0, end: 5, token: "@Plan", original: "@Plan" }],
          mentions: { files: [], sessions: [session] },
        });
      });
      expect(input.value).toBe(`${state === "active" ? "@Plan " : ""}@Plan (sessio)`);
      expect(result.current.mentionedSessions[0]?.token).toBe("@Plan (sessio)");
    },
  );
});
