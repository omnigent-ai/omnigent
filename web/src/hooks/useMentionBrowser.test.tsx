import { act, renderHook } from "@testing-library/react";
import { useRef, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished } from "vitest";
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
import { useMentionBrowser, type MentionBrowserParams } from "./useMentionBrowser";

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

/**
 * The hook on one live input, whose text is the draft. `options` and `tags` set up the destination,
 * and the input is removed after the test.
 */
function renderOnInput(
  input: FakeComposerSurface,
  options: Partial<MentionBrowserParams> = {},
  tags?: TaggedMentions,
) {
  onTestFinished(() => {
    input.unregister();
    input.element.remove();
  });
  return renderHook(() =>
    useMentionBrowser({
      mention: null,
      setMention: () => {},
      mentionEntries: [],
      text: input.value,
      setText: () => {},
      textareaRef: { current: input },
      segments: [input.value],
      initialMentions: tags,
      ...options,
    }),
  );
}

const png = (name: string) => new File([name], name, { type: "image/png" });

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
  const draft = "Read @readme.md and @Fix CI.";
  const clipboardOf = (text: string) =>
    ({
      items: [],
      getData: (format: string) => (format === "text/plain" ? text : ""),
    }) as unknown as DataTransfer;
  const bothKinds = { fileMentionsEnabled: true, sessionMentionsEnabled: true };
  const marker = (chip: string) => `[Attached: ${chip}]`;

  /** A destination input holding `text`, with both kinds of chip eligible unless `options` says so. */
  function destination(
    text = "",
    options: Partial<MentionBrowserParams> = {},
    tags?: TaggedMentions,
  ) {
    const input = createFakeComposerSurface(text);
    return { input, ...renderOnInput(input, { ...bothKinds, ...options }, tags) };
  }

  /** Copies `text` whole from a hook over it that holds `tags`, as a copy in a composer does. */
  function copyDraft(tags: TaggedMentions, text = draft) {
    const { result } = destination(text, {}, tags);
    act(() => result.current.mentionCopy.recordCopy(text, { from: 0, to: text.length }));
  }

  it.each([
    ["only sessions may be tagged", { fileMentionsEnabled: false }, ["@Fix CI"]],
    ["both kinds may be tagged", {}, ["@readme.md", "@Fix CI"]],
  ])("restores its chips when %s", (_label, options, tokens) => {
    copyDraft({ files: [readme], sessions: [fixSession] });
    const { input, result } = destination("", options);

    let restored = false;
    act(() => void (restored = result.current.mentionCopy.restorePaste(clipboardOf(draft), input)));

    expect(restored).toBe(true);
    expect(input.value).toBe(draft);
    expect(result.current.mentionTokens).toEqual(tokens);
  });

  // The copy records the readme and session chips of `draft`, or the readme chip of `large`.
  const draftRecord: MentionCopyRecord = {
    copiedText: draft,
    text: draft,
    chips: [
      { start: 5, end: 15, marker: marker("readme.md") },
      { start: 20, end: 27, marker: '[Session: "Fix CI" id=sess_fix subagent=no]' },
    ],
  };
  const large = `@readme.md ${"a".repeat(4000)}`;
  const largeRecord: MentionCopyRecord = {
    copiedText: large,
    text: large,
    chips: [{ start: 0, end: 10, marker: marker("readme.md") }],
  };
  const spacedRecord: MentionCopyRecord = {
    copiedText: "Ask @readme.md to run echo a b",
    text: "Ask @readme.md to run echo a b",
    chips: [{ start: 4, end: 14, marker: marker("readme.md") }],
  };
  const withFile = {
    ...clipboardOf(draft),
    items: [{ kind: "file", getAsFile: () => png("shot.png") }],
  } as unknown as DataTransfer;

  it.each([
    [
      "the destination takes no tags",
      { fileMentionsEnabled: false, sessionMentionsEnabled: false },
      draftRecord,
      clipboardOf(draft),
    ],
    ["the draft holds reply quotes", { hasReplyQuotes: true }, draftRecord, clipboardOf(draft)],
    ["the paste is large text", {}, largeRecord, clipboardOf(large)],
    ["the paste carries a file", {}, draftRecord, withFile],
    ["the paste is not the copied text", {}, draftRecord, clipboardOf("Read @readme.md!")],
    [
      "the paste drops a space from the copied command",
      {},
      spacedRecord,
      clipboardOf("Ask @readme.md to run echo ab"),
    ],
  ])("leaves the paste plain when %s", (_why, options, record, clipboard) => {
    rememberMentionCopy(record);
    const { input, result } = destination("", options);

    let restored = true;
    act(() => void (restored = result.current.mentionCopy.restorePaste(clipboard, input)));

    expect(restored).toBe(false);
    expect(input.value).toBe("");
    expect(result.current.mentionTokens).toEqual([]);
  });

  it("leaves the paste plain when a chip would read back as a longer tag", () => {
    // The destination's @Plan review tag would take the restored "@Plan review", so "@Plan" can't stand.
    rememberMentionCopy({
      copiedText: "@Plan review",
      text: "@Plan review",
      chips: [{ start: 0, end: 5, marker: marker("Plan") }],
    });
    const plan = { id: "s_y", title: "Plan review", isSubagent: false, token: "@Plan review" };
    const { input, result } = destination(
      "Look at @Plan review ",
      {},
      { files: [], sessions: [plan] },
    );

    let restored = true;
    act(
      () =>
        void (restored = result.current.mentionCopy.restorePaste(
          clipboardOf("@Plan review"),
          input,
        )),
    );

    expect(restored).toBe(false);
    expect(input.value).toBe("Look at @Plan review ");
  });

  it.each([
    ["climbs out of the workspace", "../secret.md"],
    ["climbs out after a folder", "notes/../../secret.md"],
    ["starts at the home folder", "~/notes.md"],
  ])("never tags a file whose path %s", (_why, path) => {
    rememberMentionCopy({
      copiedText: "@notes.md",
      text: "@notes.md",
      chips: [{ start: 0, end: 9, marker: marker(path) }],
    });
    const { input, result } = destination();

    expect(result.current.mentionCopy.restorePaste(clipboardOf("@notes.md"), input)).toBe(false);
    expect(input.value).toBe("");
  });

  it("renames a restored tag whose token another tag holds, keeping its chip's place", () => {
    // X holds @Plan and Y holds @Plan review; Z's @Plan chip is followed by " review".
    rememberMentionCopy({
      copiedText: "@Plan review",
      text: "@Plan review",
      chips: [{ start: 0, end: 5, marker: marker("Plan") }],
    });
    const x = { path: "notes/Plan", isDir: false, token: "@Plan" };
    const y = { id: "s_y", title: "Plan review", isSubagent: false, token: "@Plan review" };
    const { input, result } = destination(
      "@Plan and @Plan review ",
      {},
      { files: [x], sessions: [y] },
    );

    act(() => void result.current.mentionCopy.restorePaste(clipboardOf("@Plan review"), input));

    expect(input.value).toBe("@Plan and @Plan review @Plan (file) review");
    expect(result.current.mentionedItems).toEqual([
      x,
      { path: "Plan", isDir: false, token: "@Plan (file)" },
    ]);
    expect(result.current.mentionedSessions).toEqual([y]);
  });

  it("keeps a restored tag's token off the names the draft's pasted chips hold", () => {
    rememberMentionCopy({
      copiedText: "@Plan.png",
      text: "@Plan.png",
      chips: [{ start: 0, end: 9, marker: marker("Plan.png") }],
    });
    const { input, result } = destination();
    act(() => void result.current.attachPastedFiles([png("Plan.png")], input, []));
    expect(input.value).toBe("@Plan.png ");

    act(() => void result.current.mentionCopy.restorePaste(clipboardOf("@Plan.png"), input));

    expect(input.value).toBe("@Plan.png @Plan.png (file)");
    expect(result.current.ownedChipTokens()).toEqual(["@Plan.png"]);
    expect(result.current.mentionTokens).toEqual(["@Plan.png (file)", "@Plan.png"]);
  });

  it("reclaims a released tag with the same identity, keeping its token", () => {
    rememberMentionCopy({
      copiedText: "@readme.md",
      text: "@readme.md",
      chips: [{ start: 0, end: 10, marker: marker("readme.md") }],
    });
    const { input, result, rerender } = destination(
      "@readme.md ",
      {},
      { files: [readme], sessions: [] },
    );
    input.value = "";
    rerender();
    expect(result.current.mentionTokens).toEqual([]);

    act(() => void result.current.mentionCopy.restorePaste(clipboardOf("@readme.md"), input));

    expect(input.value).toBe("@readme.md");
    expect(result.current.mentionedItems).toEqual([readme]);
    expect(result.current.ownedMentionTokens()).toEqual(["@readme.md"]);
  });

  it("records a copied range's whole tags, with offsets into the range", () => {
    const { result } = destination(draft, {}, { files: [readme], sessions: [fixSession] });

    act(() => result.current.mentionCopy.recordCopy(draft, { from: 5, to: 16 }));

    expect(matchMentionCopy("@readme.md ")).toEqual({
      copiedText: "@readme.md ",
      text: "@readme.md ",
      chips: [{ start: 0, end: 10, marker: marker("readme.md") }],
    });
  });

  it("records only the tag a range covers whole, not the one it cuts through", () => {
    const { result } = destination(draft, {}, { files: [readme], sessions: [fixSession] });

    act(() => result.current.mentionCopy.recordCopy(draft, { from: 7, to: 27 }));

    expect(matchMentionCopy(draft.slice(7, 27))?.chips).toEqual([
      { start: 13, end: 20, marker: '[Session: "Fix CI" id=sess_fix subagent=no]' },
    ]);
  });

  it("reads an attachment's token as taken, so @Plan never matches inside @Plan.png", () => {
    // @Plan stays live at the start, so only the copy of the attachment could record it.
    const plan = { path: "Plan", isDir: false, token: "@Plan" };
    const { input, result } = destination("@Plan and ", {}, { files: [plan], sessions: [] });
    act(() => void result.current.attachPastedFiles([png("Plan.png")], input, []));
    expect(input.value).toBe("@Plan and @Plan.png ");
    expect(result.current.mentionTokens).toEqual(["@Plan", "@Plan.png"]);

    act(() => result.current.mentionCopy.recordCopy(input.value, { from: 10, to: 19 }));

    expect(matchMentionCopy("@Plan.png")).toBeNull();
  });

  it.each<[string, Partial<MentionBrowserParams>, { from: number; to: number } | null]>([
    ["a reply draft is copied", { hasReplyQuotes: true }, { from: 0, to: draft.length }],
    ["a copy has no single range", {}, null],
    [
      "the draft has no taggable kind",
      { fileMentionsEnabled: false, sessionMentionsEnabled: false },
      { from: 0, to: draft.length },
    ],
  ])("clears an earlier copy when %s", (_why, options, range) => {
    copyDraft({ files: [readme], sessions: [] });
    expect(matchMentionCopy(draft)).not.toBeNull();
    const { result } = destination(draft, options, { files: [readme], sessions: [] });

    act(() => result.current.mentionCopy.recordCopy(draft, range));

    expect(matchMentionCopy(draft)).toBeNull();
  });

  it("leaves the paste plain, and the tags unchanged, when the input refuses the insert", () => {
    copyDraft({ files: [readme], sessions: [fixSession] });
    const input = createFakeComposerSurface("", { locked: true });
    const { result } = renderOnInput(input, {
      fileMentionsEnabled: true,
      sessionMentionsEnabled: true,
    });

    let restored = true;
    act(() => void (restored = result.current.mentionCopy.restorePaste(clipboardOf(draft), input)));

    expect(restored).toBe(false);
    expect(input.value).toBe("");
    expect(result.current.mentionTokens).toEqual([]);
  });

  it("does not duplicate a tag when two copies restore before a render", () => {
    rememberMentionCopy({
      copiedText: "@Fix CI ",
      text: "@Fix CI ",
      chips: [{ start: 0, end: 7, marker: '[Session: "Fix CI" id=sess_fix subagent=no]' }],
    });
    const { input, result } = destination();

    act(() => {
      result.current.mentionCopy.restorePaste(clipboardOf("@Fix CI "), input);
      result.current.mentionCopy.restorePaste(clipboardOf("@Fix CI "), input);
    });

    expect(input.value).toBe("@Fix CI @Fix CI ");
    expect(result.current.mentionedSessions).toEqual([fixSession]);
  });

  it("keeps a chip for the session the composer sends to as its copied label", () => {
    copyDraft({ files: [readme], sessions: [fixSession] });
    const { input, result } = destination("", { currentSessionId: fixSession.id });

    act(() => void result.current.mentionCopy.restorePaste(clipboardOf(draft), input));

    expect(input.value).toBe(draft);
    expect(result.current.mentionTokens).toEqual(["@readme.md"]);
  });
});
