// The Link toolbar button and form, driving a real headless editor with the
// file editor's link setup.

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { Editor } from "@tiptap/core";
import { Markdown } from "@tiptap/markdown";
import { StarterKit } from "@tiptap/starter-kit";
import { chordMatches } from "@/lib/shortcuts/chord";
import { LINK_CHORD } from "@/lib/shortcuts/editorOwnedChords";
import { LinkToolbarButton } from "./MarkdownLinkEditor";
import { LinkFormShortcut } from "./markdownLinkEdit";
import { applyExternalMarkdown } from "./TipTapEditorHelpers";
import { ImageAwareLink } from "./TipTapWorkspaceImage";

let editor: Editor | null = null;
let mount: HTMLElement | null = null;

afterEach(() => {
  cleanup();
  editor?.destroy();
  mount?.remove();
  editor = null;
  mount = null;
});

function renderButton(content: string): Editor {
  mount = document.createElement("div");
  document.body.appendChild(mount);
  editor = new Editor({
    element: mount,
    extensions: [
      StarterKit.configure({ link: false }),
      ImageAwareLink.configure({ openOnClick: false, autolink: false }),
      Markdown,
      LinkFormShortcut,
    ],
    content,
    contentType: "markdown",
  });
  render(<LinkToolbarButton editor={editor} />);
  return editor;
}

function select(ed: Editor, text: string): void {
  let from = -1;
  ed.state.doc.descendants((node, pos) => {
    if (from < 0 && node.isText && node.text!.includes(text)) {
      from = pos + node.text!.indexOf(text);
    }
  });
  act(() => {
    ed.commands.setTextSelection({ from, to: from + text.length });
  });
}

/** The popover returns focus on a timer after it unmounts; the editor focuses a frame later. */
async function flushFocusReturn(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    await new Promise((resolve) => {
      requestAnimationFrame(resolve);
    });
  });
}

function urlField(): HTMLInputElement {
  return screen.getByLabelText("URL");
}

describe("LinkToolbarButton", () => {
  it("links the selected text to the typed URL from the toolbar", async () => {
    const user = userEvent.setup();
    const ed = renderButton("Read the guide today.");
    select(ed, "the guide");

    await user.click(screen.getByRole("button", { name: "Link" }));
    expect(urlField()).toHaveFocus();
    // Linking selected text needs no Text field.
    expect(screen.queryByLabelText("Text")).toBeNull();
    await user.type(urlField(), "javascript:alert(1){Enter}");
    expect(screen.getByRole("alert")).toHaveTextContent("This kind of link isn't allowed.");
    expect(urlField()).toHaveAttribute("aria-invalid", "true");
    expect(ed.getMarkdown()).toBe("Read the guide today.");

    await user.clear(urlField());
    await user.type(urlField(), "example.com/guide{Enter}");

    expect(ed.getMarkdown()).toBe("Read [the guide](https://example.com/guide) today.");
    expect(screen.queryByLabelText("URL")).toBeNull();
  });

  it("opens from the keyboard shortcut pressed in the editor", async () => {
    const user = userEvent.setup();
    const ed = renderButton("Read the guide today.");
    select(ed, "guide");
    const shortcut = { key: "U", code: "KeyU", ctrlKey: true, shiftKey: true };
    // The chord the toolbar advertises is the one the editor binds.
    expect(chordMatches(LINK_CHORD, { ...shortcut, metaKey: false, altKey: false }, false)).toBe(
      true,
    );
    fireEvent.keyDown(document.body, shortcut);
    expect(screen.queryByLabelText("URL")).toBeNull();

    fireEvent.keyDown(ed.view.dom, shortcut);
    expect(urlField()).toHaveFocus();
    await user.type(urlField(), "https://example.com{Enter}");
    expect(ed.getMarkdown()).toBe("Read the [guide](https://example.com) today.");
  });

  it("keeps Ctrl+U for underline", () => {
    const ed = renderButton("Read the guide today.");
    select(ed, "guide");
    fireEvent.keyDown(ed.view.dom, { key: "u", code: "KeyU", ctrlKey: true });
    expect(screen.queryByLabelText("URL")).toBeNull();
    expect(ed.isActive("underline")).toBe(true);
  });

  it("inserts a new link with its text at the caret", async () => {
    const user = userEvent.setup();
    const ed = renderButton("See: ");
    act(() => {
      ed.commands.setTextSelection(ed.state.doc.content.size - 1);
    });

    await user.click(screen.getByRole("button", { name: "Link" }));
    await user.type(urlField(), "https://example.com/docs");
    await user.type(screen.getByLabelText("Text"), "the docs");
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(ed.getMarkdown()).toBe("See: [the docs](https://example.com/docs)");
  });

  it("edits and removes the link under the caret", async () => {
    const user = userEvent.setup();
    const ed = renderButton("Open [the plan](plan.md) first.");
    select(ed, "plan");
    act(() => {
      ed.commands.setTextSelection(ed.state.selection.from);
    });

    await user.click(screen.getByRole("button", { name: "Edit link" }));
    expect(urlField()).toHaveValue("plan.md");
    await user.clear(urlField());
    await user.type(urlField(), "docs/plan.md{Enter}");
    expect(ed.getMarkdown()).toBe("Open [the plan](docs/plan.md) first.");

    await user.click(screen.getByRole("button", { name: "Edit link" }));
    await user.click(screen.getByRole("button", { name: "Remove link" }));
    expect(ed.getMarkdown()).toBe("Open the plan first.");
    expect(screen.getByRole("button", { name: "Link" })).toBeInTheDocument();
  });

  it("closes without editing when another writer replaces the document", async () => {
    const user = userEvent.setup();
    const ed = renderButton("# Release notes\n\nRead the rollout guide before Friday.");
    select(ed, "guide");

    await user.click(screen.getByRole("button", { name: "Link" }));
    await user.type(urlField(), "https://example.com/guide");
    act(() => {
      applyExternalMarkdown(ed, "# Release notes v2\n\nRead the rollout guide before Friday.");
    });
    expect(screen.queryByLabelText("URL")).toBeNull();
    // Focus stays out of the editor, so further typing can't land in the document.
    await flushFocusReturn();
    expect(ed.view.dom.contains(document.activeElement)).toBe(false);
    expect(ed.getMarkdown()).toBe("# Release notes v2\n\nRead the rollout guide before Friday.");
  });

  it("leaves focus where the user clicked outside the form", async () => {
    const user = userEvent.setup();
    const ed = renderButton("Click here.");
    const elsewhere = document.createElement("input");
    elsewhere.setAttribute("aria-label", "Elsewhere");
    document.body.appendChild(elsewhere);
    select(ed, "here");

    await user.click(screen.getByRole("button", { name: "Link" }));
    await user.type(urlField(), "https://example.com");
    await user.click(elsewhere);
    await flushFocusReturn();
    await user.keyboard("typed");
    expect(elsewhere).toHaveValue("typed");
    expect(ed.getMarkdown()).toBe("Click here.");
    elsewhere.remove();
  });

  it("returns focus to the editor when the Link button closes the form", async () => {
    // Focusing scrolls the caret into view, which measures a Range jsdom can't lay out.
    const rect = { top: 0, bottom: 10, left: 0, right: 10, width: 10, height: 10 };
    const { getClientRects } = Range.prototype;
    Range.prototype.getClientRects = () => [rect] as unknown as DOMRectList;
    Range.prototype.getBoundingClientRect = () => rect as DOMRect;
    try {
      const user = userEvent.setup();
      const ed = renderButton("Click here.");
      select(ed, "here");

      await user.click(screen.getByRole("button", { name: "Link" }));
      await user.type(urlField(), "https://example.com");
      await user.click(screen.getByRole("button", { name: "Link" }));
      expect(screen.queryByLabelText("URL")).toBeNull();
      await flushFocusReturn();
      expect(ed.view.dom.contains(document.activeElement)).toBe(true);
      expect(ed.getMarkdown()).toBe("Click here.");
    } finally {
      Range.prototype.getClientRects = getClientRects;
      Reflect.deleteProperty(Range.prototype, "getBoundingClientRect");
    }
  });

  it("leaves the document unchanged when cancelled", async () => {
    const user = userEvent.setup();
    const ed = renderButton("Click here.");
    select(ed, "here");

    await user.click(screen.getByRole("button", { name: "Link" }));
    await user.type(urlField(), "https://example.com");
    await user.keyboard("{Escape}");
    expect(screen.queryByLabelText("URL")).toBeNull();
    expect(ed.getMarkdown()).toBe("Click here.");
  });

  it("is disabled inside a code block", () => {
    const ed = renderButton("```\nconst x = 1;\n```");
    act(() => {
      ed.commands.setTextSelection(3);
    });
    expect(screen.getByRole("button", { name: "Link" })).toBeDisabled();
  });
});
