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
import type { MentionState, SessionMention, TaggedMentions } from "@/lib/composerMentions";
import { matchMentionCopy, rememberMentionCopy, type MentionCopyRecord } from "@/lib/mentionCopy";
import { PASTE_ATTACHMENT_THRESHOLD } from "@/lib/pastedAttachments";
import { useMentionBrowser, type MentionBrowserParams } from "./useMentionBrowser";

const childId = "conv_hook_child";
const readme = { path: "readme.md", isDir: false, token: "@readme.md" };
const fixSession = { id: "sess_fix", title: "Fix CI", isSubagent: false, token: "@Fix CI" };
const otherSession = { id: "sess_other", title: "Other", isSubagent: false, token: "@Other" };
const NO_TAGS: TaggedMentions = { files: [], sessions: [] };
const both = {
  fileMentionsEnabled: true,
  findSession: (id: string) => [fixSession, otherSession].find((session) => session.id === id),
};

function renderOnInput(
  value: FakeComposerSurface | string = "",
  options: Partial<MentionBrowserParams> = {},
  tags?: TaggedMentions,
  locked = false,
) {
  const input = typeof value === "string" ? createFakeComposerSurface(value, { locked }) : value;
  onTestFinished(() => {
    input.unregister();
    input.element.remove();
  });
  const hook = renderHook(() =>
    useMentionBrowser({
      mention: null,
      setMention: () => {},
      mentionEntries: [],
      text: input.value,
      setText: () => {},
      textareaRef: { current: input },
      segments: [input.value],
      initialMentions: tags,
      ...both,
      ...options,
    }),
  );
  return { input, ...hook };
}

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

describe("mention copy", () => {
  const text = "Read @readme.md and @Fix CI.";
  const marker = (path: string) => `[Attached: ${path}]`;
  const sessionMarker = '[Session: "Fix CI" id=sess_fix subagent=no]';
  const record: MentionCopyRecord = {
    copiedText: text,
    text,
    chips: [
      { start: 5, end: 15, marker: marker("readme.md") },
      { start: 20, end: 27, marker: sessionMarker },
    ],
  };
  const clipboard = (value: string, files: File[] = []) =>
    ({
      items: files.map((file) => ({ kind: "file", getAsFile: () => file })),
      getData: (format: string) => (format === "text/plain" ? value : ""),
    }) as unknown as DataTransfer;

  function paste(result: ReturnType<typeof renderOnInput>, data = clipboard(text)) {
    let restored = false;
    act(() => {
      restored = result.result.current.mentionCopy.restorePaste(data, result.input);
    });
    return restored;
  }

  it.each([
    ["both", {}, ["@readme.md", "@Fix CI"]],
    ["sessions only", { fileMentionsEnabled: false }, ["@Fix CI"]],
    ["no session resolver", { findSession: undefined }, ["@readme.md"]],
    ["session not loaded", { findSession: () => undefined }, ["@readme.md"]],
  ])("restores only the permitted kinds when %s", (_label, options, expected) => {
    rememberMentionCopy(record);
    const target = renderOnInput("", options);
    expect(paste(target)).toBe(true);
    expect(target.input.value).toBe(text);
    expect(target.result.current.mentionTokens).toEqual(expected);
  });

  it.each([undefined, () => undefined])("leaves an unknown session label plain", (findSession) => {
    const copied = "@Fix CI";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: sessionMarker }],
    });
    const target = renderOnInput("", { findSession });
    expect(paste(target, clipboard(copied))).toBe(false);
    expect(target.input.value).toBe("");
    expect(target.result.current.mentionedSessions).toEqual([]);
  });

  it.each([
    [true, false],
    [false, true],
  ])("uses the destination subagent flag %s over copied flag %s", (destinationFlag, copiedFlag) => {
    const copied = "@Fix CI";
    const copiedMarker = `[Session: "Fix CI" id=sess_fix subagent=${copiedFlag ? "yes" : "no"}]`;
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: copiedMarker }],
    });
    const row = { id: "sess_fix", title: "Fix CI", isSubagent: destinationFlag };
    const target = renderOnInput("", { findSession: (id) => (id === row.id ? row : undefined) });
    expect(paste(target, clipboard(copied))).toBe(true);
    expect(target.result.current.mentionedSessions).toEqual([{ ...row, token: copied }]);
  });

  it("reuses a live tag unchanged only when its token matches the copied label", () => {
    rememberMentionCopy(record);
    const row = { ...fixSession, isSubagent: true };
    const matching = renderOnInput(
      "@Fix CI ",
      { findSession: () => row },
      { files: [], sessions: [fixSession] },
    );
    expect(paste(matching)).toBe(true);
    expect(matching.result.current.mentionedSessions).toEqual([fixSession]);

    const existing = { ...fixSession, token: "@Fix CI (other)" };
    const target = renderOnInput("@Fix CI (other) ", {}, { files: [], sessions: [existing] });
    expect(paste(target)).toBe(true);
    expect(target.input.value).toBe(`@Fix CI (other) ${text}`);
    expect(target.result.current.mentionedSessions).toEqual([existing]);
    expect(target.result.current.mentionedItems).toEqual([readme]);

    const suffixed = "@Fix CI (sess_f)";
    rememberMentionCopy({
      copiedText: suffixed,
      text: suffixed,
      chips: [{ start: 0, end: suffixed.length, marker: sessionMarker }],
    });
    const live = renderOnInput("@Fix CI ", {}, { files: [], sessions: [fixSession] });
    expect(paste(live, clipboard(suffixed))).toBe(false);
    expect(live.input.value).toBe("@Fix CI ");
    expect(live.result.current.mentionedSessions).toEqual([fixSession]);
  });

  it.each([
    ["session", "@Other", sessionMarker, {}],
    ["file", "@other.md", marker("readme.md"), {}],
    [
      "renamed session",
      "@Fix CI",
      sessionMarker,
      { findSession: () => ({ id: "sess_fix", title: "Renamed", isSubagent: false }) },
    ],
  ])("leaves a mismatched %s label plain", (_kind, copied, chipMarker, options) => {
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: chipMarker }],
    });
    const target = renderOnInput("", options);
    expect(paste(target, clipboard(copied))).toBe(false);
    expect(target.input.value).toBe("");
    expect(target.result.current.mentionTokens).toEqual([]);
    expect(target.result.current.mentionedSessions).toEqual([]);
    expect(target.result.current.mentionedItems).toEqual([]);
  });

  it.each([
    [
      "file",
      "@readme.md (file)",
      marker("readme.md"),
      [{ ...readme, token: "@readme.md (file)" }],
      [],
    ],
    [
      "numbered file",
      "@readme.md (2)",
      marker("readme.md"),
      [{ ...readme, token: "@readme.md (2)" }],
      [],
    ],
    [
      "session",
      "@Fix CI (sess_f)",
      sessionMarker,
      [],
      [{ ...fixSession, token: "@Fix CI (sess_f)" }],
    ],
    [
      "numbered session",
      "@Fix CI (2)",
      sessionMarker,
      [],
      [{ ...fixSession, token: "@Fix CI (2)" }],
    ],
  ])(
    "keeps a copied %s suffix in an empty destination",
    (_kind, copied, chipMarker, files, sessions) => {
      rememberMentionCopy({
        copiedText: copied,
        text: copied,
        chips: [{ start: 0, end: copied.length, marker: chipMarker }],
      });
      const target = renderOnInput();
      expect(paste(target, clipboard(copied))).toBe(true);
      expect(target.input.value).toBe(copied);
      expect(target.result.current.mentionedItems).toEqual(files);
      expect(target.result.current.mentionedSessions).toEqual(sessions);
    },
  );

  it("renames a copied suffix when the destination already owns it", () => {
    const copied = "@readme.md (file)";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: marker("readme.md") }],
    });
    const existing = { id: "s_other", title: "readme.md (file)", isSubagent: false, token: copied };
    const target = renderOnInput(`${copied} `, {}, { files: [], sessions: [existing] });
    expect(paste(target, clipboard(copied))).toBe(true);
    expect(target.input.value).toBe("@readme.md (file) @readme.md");
    expect(target.result.current.mentionedItems).toEqual([readme]);
    expect(target.result.current.mentionedSessions).toEqual([existing]);
  });

  it.each([
    ["file", "@readme.md (files)", marker("readme.md")],
    ["session", "@Fix CI (sess_wrong)", sessionMarker],
  ])("leaves a near-miss %s suffix plain", (_kind, copied, chipMarker) => {
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: chipMarker }],
    });
    const target = renderOnInput();
    expect(paste(target, clipboard(copied))).toBe(false);
    expect(target.input.value).toBe("");
    expect(target.result.current.mentionTokens).toEqual([]);
  });

  it.each(["Plan  review", "  Plan review  ", 'Plan "review"'])(
    "restores a session using the canonical token for %s",
    (title) => {
      const copied = "@Plan review";
      const copiedMarker = '[Session: "Plan review" id=s_plan subagent=no]';
      rememberMentionCopy({
        copiedText: copied,
        text: copied,
        chips: [{ start: 0, end: copied.length, marker: copiedMarker }],
      });
      const row = { id: "s_plan", title, isSubagent: false };
      const target = renderOnInput("", { findSession: () => row });
      expect(paste(target, clipboard(copied))).toBe(true);
      expect(target.input.value).toBe(copied);
      expect(target.result.current.mentionedSessions).toEqual([{ ...row, token: copied }]);
    },
  );

  it("normalizes a copied nonbreaking space before insertion", () => {
    const copied = "Read\u00a0@readme.md";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 5, end: 15, marker: marker("readme.md") }],
    });
    const target = renderOnInput();
    expect(paste(target, clipboard("Read @readme.md"))).toBe(true);
    expect(target.input.value).toBe("Read @readme.md");
    expect(target.result.current.mentionTokens).toEqual(["@readme.md"]);
  });

  it("ignores forged HTML even when the plain text matches a recorded copy", () => {
    rememberMentionCopy(record);
    expect(matchMentionCopy(text)).toEqual(record);
    const getData = vi.fn((format: string) =>
      format === "text/plain"
        ? text
        : '<span data-omnigent-mention="[Attached: other.md]">@readme.md</span>',
    );
    const target = renderOnInput();
    expect(paste(target, { items: [], getData } as unknown as DataTransfer)).toBe(true);
    expect(target.result.current.mentionTokens).toEqual(["@readme.md", "@Fix CI"]);
    expect(target.result.current.mentionedItems).toEqual([readme]);
    expect(getData.mock.calls.every(([format]) => format === "text/plain")).toBe(true);
  });

  const large = `@readme.md ${"x".repeat(PASTE_ATTACHMENT_THRESHOLD.characters)}`;
  const largeRecord = {
    copiedText: large,
    text: large,
    chips: [{ start: 0, end: 10, marker: marker("readme.md") }],
  };
  it.each([
    [
      "disabled kinds",
      { fileMentionsEnabled: false, findSession: undefined },
      record,
      clipboard(text),
      false,
    ],
    ["reply quotes", { hasReplyQuotes: true }, record, clipboard(text), false],
    [
      "file paste",
      {},
      record,
      clipboard(text, [new File(["x"], "x.png", { type: "image/png" })]),
      false,
    ],
    [
      "file list without items",
      {},
      record,
      { ...clipboard(text), files: [new File(["x"], "x.png")] } as unknown as DataTransfer,
      false,
    ],
    [
      "file item without a file",
      {},
      record,
      {
        ...clipboard(text),
        items: [{ kind: "file", getAsFile: () => null }],
      } as unknown as DataTransfer,
      false,
    ],
    ["large text", {}, largeRecord, clipboard(large), false],
    ["different text", {}, record, clipboard(`${text}!`), false],
    ["refused insertion", {}, record, clipboard(text), true],
  ])("declines %s without changing the draft or tags", (_reason, options, copy, data, locked) => {
    rememberMentionCopy(copy);
    expect(matchMentionCopy(copy.copiedText)).toEqual(copy);
    const target = renderOnInput(
      "@Other ",
      options,
      { files: [], sessions: [otherSession] },
      locked,
    );
    expect(paste(target, data)).toBe(false);
    expect(target.input.value).toBe("@Other ");
    expect(target.result.current.mentionedSessions).toEqual([otherSession]);
  });

  it.each([
    ["../secret.md", false],
    ["notes/../../secret.md", false],
    ["notes\\..\\secret.md", false],
    ["\\outside.md", false],
    ["C:outside.md", false],
    ["C:3-5", false],
    ["~/notes.md", false],
    ["notes/a..b", true],
  ])("applies file eligibility to %s", (path, eligible) => {
    const copied = `@${path}`;
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: marker(path) }],
    });
    const target = renderOnInput();
    expect(paste(target, clipboard(copied))).toBe(eligible);
    expect(target.input.value).toBe(eligible ? copied : "");
    expect(target.result.current.mentionedItems).toEqual(
      eligible ? [{ path, isDir: false, token: copied }] : [],
    );
  });

  it("does not turn a file containing a session marker into a session tag", () => {
    const path = `plans/${sessionMarker}`;
    const copied = `@${path}`;
    const source = renderOnInput(copied, {}, { files: [{ path, isDir: false }], sessions: [] });
    act(() => source.result.current.mentionCopy.recordCopy(copied, { from: 0, to: copied.length }));
    expect(matchMentionCopy(copied)?.chips).toEqual([
      { start: 0, end: copied.length, marker: marker(path) },
    ]);
    const target = renderOnInput();
    expect(paste(target, clipboard(copied))).toBe(false);
    expect(target.input.value).toBe("");
    expect(target.result.current.mentionedSessions).toEqual([]);
  });

  it("declines a chip swallowed by a longer existing token", () => {
    const copied = "@Plan review";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: 5, marker: marker("Plan") }],
    });
    const longer = { id: "s_y", title: "Plan review", isSubagent: false, token: copied };
    const target = renderOnInput("@Plan review ", {}, { files: [], sessions: [longer] });
    expect(paste(target, clipboard(copied))).toBe(false);
    expect(target.input.value).toBe("@Plan review ");
    expect(target.result.current.mentionedSessions).toEqual([longer]);
  });

  it("renames a colliding tag at its original position", () => {
    const copied = "@Plan review";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: 5, marker: marker("Plan") }],
    });
    const existing = { path: "notes/Plan", isDir: false, token: "@Plan" };
    const target = renderOnInput("@Plan ", {}, { files: [existing], sessions: [] });
    expect(paste(target, clipboard(copied))).toBe(true);
    expect(target.input.value).toBe("@Plan @Plan (file) review");
    expect(target.result.current.mentionedItems).toEqual([
      existing,
      { path: "Plan", isDir: false, token: "@Plan (file)" },
    ]);
  });

  it("reserves attachment tokens and reclaims released tags", () => {
    const copied = "@readme.md";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: marker("readme.md") }],
    });
    const target = renderOnInput("@readme.md ", {}, { files: [readme], sessions: [] });
    target.input.value = "";
    target.rerender();
    expect(target.result.current.mentionTokens).toEqual([]);
    expect(paste(target, clipboard(copied))).toBe(true);
    expect(target.result.current.mentionedItems).toEqual([readme]);
    const attachmentTarget = renderOnInput();
    act(() => {
      attachmentTarget.result.current.attachPastedFiles(
        [new File(["x"], "readme.md")],
        attachmentTarget.input,
        [],
      );
    });
    expect(paste(attachmentTarget, clipboard(copied))).toBe(true);
    expect(attachmentTarget.input.value).toBe("@readme.md @readme.md (file)");
  });

  it("reclaims a released session with the destination's subagent flag", () => {
    const copied = "@Fix CI";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: copied.length, marker: sessionMarker }],
    });
    const row = { id: "sess_fix", title: "Fix CI", isSubagent: true };
    const target = renderOnInput(
      `${copied} `,
      { findSession: () => row },
      { files: [], sessions: [fixSession] },
    );
    target.input.value = "";
    target.rerender();
    expect(target.result.current.mentionedSessions).toEqual([]);
    expect(paste(target, clipboard(copied))).toBe(true);
    expect(target.result.current.mentionedSessions).toEqual([{ ...row, token: copied }]);
  });

  it("deduplicates two same-tick pastes and can immediately record them", () => {
    const copied = "@Fix CI ";
    rememberMentionCopy({
      copiedText: copied,
      text: copied,
      chips: [{ start: 0, end: 7, marker: sessionMarker }],
    });
    const target = renderOnInput();
    act(() => {
      expect(target.result.current.mentionCopy.restorePaste(clipboard(copied), target.input)).toBe(
        true,
      );
      expect(target.result.current.mentionCopy.restorePaste(clipboard(copied), target.input)).toBe(
        true,
      );
      target.result.current.mentionCopy.recordCopy(target.input.value, {
        from: 0,
        to: copied.length,
      });
    });
    expect(target.input.value).toBe(copied.repeat(2));
    expect(target.result.current.mentionedSessions).toEqual([fixSession]);
    expect(matchMentionCopy(copied)?.chips).toEqual([{ start: 0, end: 7, marker: sessionMarker }]);
  });

  it("records offsets for complete tokens, not partial or swallowed ones", () => {
    const target = renderOnInput(text, {}, { files: [readme], sessions: [fixSession] });
    act(() => target.result.current.mentionCopy.recordCopy(text, { from: 7, to: 27 }));
    expect(matchMentionCopy(text.slice(7, 27))?.chips).toEqual([
      { start: 13, end: 20, marker: sessionMarker },
    ]);
    const plan = { path: "Plan", isDir: false, token: "@Plan" };
    const attachmentTarget = renderOnInput("@Plan and ", {}, { files: [plan], sessions: [] });
    act(() => {
      attachmentTarget.result.current.attachPastedFiles(
        [new File(["x"], "Plan.png")],
        attachmentTarget.input,
        [],
      );
    });
    act(() =>
      attachmentTarget.result.current.mentionCopy.recordCopy(attachmentTarget.input.value, {
        from: 10,
        to: 19,
      }),
    );
    expect(matchMentionCopy("@Plan.png")).toBeNull();
  });

  it.each([
    [{ hasReplyQuotes: true }, { from: 0, to: text.length }],
    [{}, null],
    [
      { fileMentionsEnabled: false, findSession: undefined },
      { from: 0, to: text.length },
    ],
  ])("clears an earlier copy for ineligible source %o", (options, range) => {
    rememberMentionCopy(record);
    expect(matchMentionCopy(text)).toEqual(record);
    const target = renderOnInput(text, options, { files: [readme], sessions: [fixSession] });
    target.input.element.dispatchEvent(new Event("copy", { bubbles: true }));
    act(() => target.result.current.mentionCopy.recordCopy(text, range));
    expect(matchMentionCopy(text)).toBeNull();
  });
});
