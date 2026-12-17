// Link form edits against a real headless editor with the file editor's link setup.

import { afterEach, describe, expect, it } from "vitest";
import { Editor } from "@tiptap/core";
import { Markdown } from "@tiptap/markdown";
import { StarterKit } from "@tiptap/starter-kit";
import { isUserEditUpdate } from "./codeBlockLanguageEdit";
import {
  applyLink,
  isAllowedLinkHref,
  isLinkTargetCurrent,
  linkTargetAt,
  normalizeLinkHref,
  removeLink,
} from "./markdownLinkEdit";
import { createMarkdownDocumentExtensions } from "./markdownDocumentExtensions";
import { applyExternalMarkdown } from "./TipTapEditorHelpers";
import { ImageAwareLink } from "./TipTapWorkspaceImage";

const editors: Editor[] = [];

afterEach(() => {
  for (const ed of editors.splice(0)) ed.destroy();
});

function makeEditor(content: string): Editor {
  const editor = new Editor({
    extensions: [
      StarterKit.configure({ link: false }),
      ImageAwareLink.configure({ openOnClick: false, autolink: false }),
      Markdown,
    ],
    content,
    contentType: "markdown",
  });
  editors.push(editor);
  return editor;
}

/** The document position of `text`'s first character. */
function positionOf(ed: Editor, text: string): number {
  let found = -1;
  ed.state.doc.descendants((node, pos) => {
    if (found >= 0 || !node.isText) return;
    const index = node.text!.indexOf(text);
    if (index >= 0) found = pos + index;
  });
  if (found < 0) throw new Error(`"${text}" is not in the document`);
  return found;
}

function select(ed: Editor, text: string): void {
  const from = positionOf(ed, text);
  ed.commands.setTextSelection({ from, to: from + text.length });
}

describe("normalizeLinkHref", () => {
  it.each([
    ["  https://example.com  ", "https://example.com"],
    ["tel:+15555550100", "tel:+15555550100"],
    ["docs.example.com/guide?x=1#top", "https://docs.example.com/guide?x=1#top"],
    ["example.com:8080/path", "https://example.com:8080/path"],
    ["localhost:3000/app", "http://localhost:3000/app"],
    ["someone@example.com", "mailto:someone@example.com"],
    // A bare name with nothing after it needs a common web TLD to count as a host.
    ["www.example.de", "https://www.example.de"],
    ["example.de/page", "https://example.de/page"],
    ["example.de", "example.de"],
    ["docs.example.org/guide", "https://docs.example.org/guide"],
    ["docs/notes.org", "docs/notes.org"],
    ["notes.md", "notes.md"],
    ["main.go", "main.go"],
    ["index.css#theme", "index.css#theme"],
    ["../plan.md#steps", "../plan.md#steps"],
    ["release-v2.1", "release-v2.1"],
    ["", ""],
  ])("%j becomes %j", (input, expected) => {
    expect(normalizeLinkHref(input)).toBe(expected);
  });
});

describe("linkTargetAt", () => {
  it("targets a selection, an existing link under the caret, or an insert at the caret", () => {
    const ed = makeEditor("Plain words and [a link](https://example.com/x) here.");
    select(ed, "words");
    expect(linkTargetAt(ed)).toMatchObject({ mode: "selection", href: "" });

    const linkStart = positionOf(ed, "a link");
    ed.commands.setTextSelection(linkStart + 2);
    const linkEdit = {
      mode: "edit",
      from: linkStart,
      to: linkStart + "a link".length,
      href: "https://example.com/x",
    };
    expect(linkTargetAt(ed)).toMatchObject(linkEdit);
    // A caret just after the link edits it too.
    ed.commands.setTextSelection(linkStart + "a link".length);
    expect(linkTargetAt(ed)).toMatchObject(linkEdit);

    // Part of the link's text still edits the whole link.
    select(ed, "link");
    expect(linkTargetAt(ed)).toMatchObject(linkEdit);
    // A selection reaching past the link links it as new text and offers no Remove.
    const pastLink = positionOf(ed, "link");
    ed.commands.setTextSelection({ from: pastLink, to: positionOf(ed, " here") + 3 });
    expect(linkTargetAt(ed)).toMatchObject({ mode: "selection", from: pastLink, href: "" });

    ed.commands.setTextSelection(positionOf(ed, "here") + 1);
    expect(linkTargetAt(ed)).toMatchObject({ mode: "insert", href: "" });
  });

  it("edits the link before a caret between two adjacent links", () => {
    const ed = makeEditor("[one](https://example.com/1)[two](https://example.com/2)");
    const two = positionOf(ed, "two");
    ed.commands.setTextSelection(two);
    expect(linkTargetAt(ed)).toMatchObject({
      mode: "edit",
      from: positionOf(ed, "one"),
      to: two,
      href: "https://example.com/1",
    });
  });
});

describe("applyLink and removeLink", () => {
  it("links selected text as one user edit and leaves the caret after it", () => {
    const ed = makeEditor("Read the guide today.");
    select(ed, "the guide");
    const userEdits: boolean[] = [];
    ed.on("update", ({ transaction }) => userEdits.push(isUserEditUpdate(false, transaction)));

    expect(applyLink(ed, linkTargetAt(ed), "https://example.com/guide")).toBe(true);
    expect(ed.getMarkdown()).toBe("Read [the guide](https://example.com/guide) today.");
    expect(userEdits).toEqual([true]);
    expect(ed.state.selection.empty).toBe(true);
    expect(ed.state.selection.from).toBe(positionOf(ed, " today"));
  });

  it("inserts new linked text at the caret, defaulting the text to the URL", () => {
    const ed = makeEditor("See: ");
    ed.commands.setTextSelection(ed.state.doc.content.size - 1);
    expect(applyLink(ed, linkTargetAt(ed), "https://example.com", "the docs")).toBe(true);
    expect(ed.getMarkdown()).toBe("See: [the docs](https://example.com)");
    // Typing after the inserted link isn't part of it.
    ed.commands.insertContent(" now");
    expect(ed.getMarkdown()).toBe("See: [the docs](https://example.com) now");

    const other = makeEditor("See: ");
    other.commands.setTextSelection(other.state.doc.content.size - 1);
    applyLink(other, linkTargetAt(other), "https://example.com");
    expect(other.getMarkdown()).toBe("See: [https://example.com](https://example.com)");
  });

  it("changes the whole link under the caret, and removes it", () => {
    const ed = makeEditor("Open [the plan](plan.md) first.");
    ed.commands.setTextSelection(positionOf(ed, "plan") + 1);
    applyLink(ed, linkTargetAt(ed), "docs/rollout plan.md");
    // A destination with spaces is written in angle brackets so it stays a link.
    expect(ed.getMarkdown()).toBe("Open [the plan](<docs/rollout plan.md>) first.");
    expect(makeEditor(ed.getMarkdown()).getMarkdown()).toBe(ed.getMarkdown());

    ed.commands.setTextSelection(positionOf(ed, "the plan") + 3);
    expect(removeLink(ed, linkTargetAt(ed))).toBe(true);
    expect(ed.getMarkdown()).toBe("Open the plan first.");
  });

  it("rejects destinations the Link extension disallows without changing the document", () => {
    const ed = makeEditor("Click here.");
    select(ed, "here");
    expect(isAllowedLinkHref(ed, "javascript:alert(1)")).toBe(false);
    expect(applyLink(ed, linkTargetAt(ed), "javascript:alert(1)")).toBe(false);
    expect(ed.getMarkdown()).toBe("Click here.");
  });

  it("can't link inside a code block", () => {
    const ed = makeEditor("```\nconst x = 1;\n```");
    ed.commands.setTextSelection(3);
    expect(isAllowedLinkHref(ed, "https://example.com")).toBe(false);
    expect(applyLink(ed, linkTargetAt(ed), "https://example.com")).toBe(false);
  });

  it("refuses a target taken before another writer replaced the document", () => {
    const ed = makeEditor("# Release notes\n\nRead the rollout guide before Friday.");
    select(ed, "guide");
    const target = linkTargetAt(ed);
    applyExternalMarkdown(ed, "# Release notes v2\n\nRead the rollout guide before Friday.");

    expect(isLinkTargetCurrent(ed, target)).toBe(false);
    expect(applyLink(ed, target, "https://example.com/guide")).toBe(false);
    expect(removeLink(ed, { ...target, mode: "selection" })).toBe(false);
    expect(ed.getMarkdown()).toBe("# Release notes v2\n\nRead the rollout guide before Friday.");
    expect(isLinkTargetCurrent(ed, linkTargetAt(ed))).toBe(true);
  });

  it("saves a label with brackets so it reloads as the same link", () => {
    const fileEditor = () =>
      new Editor({
        extensions: createMarkdownDocumentExtensions("conversation", "doc.md"),
        content: "See: ",
        contentType: "markdown",
      });
    const ed = fileEditor();
    editors.push(ed);
    ed.commands.setTextSelection(ed.state.doc.content.size - 1);
    applyLink(ed, linkTargetAt(ed), "https://example.com", "a]b [c");

    const reloaded = fileEditor();
    editors.push(reloaded);
    reloaded.commands.setContent(ed.getMarkdown(), { contentType: "markdown" });
    reloaded.commands.setTextSelection(reloaded.state.doc.content.size - 2);
    expect(linkTargetAt(reloaded)).toMatchObject({ mode: "edit", href: "https://example.com" });
    expect(reloaded.state.doc.textContent).toBe("See: a]b [c");
  });
});
