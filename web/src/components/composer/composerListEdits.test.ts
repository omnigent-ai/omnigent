// Markdown list edits for Space, the newline key, Tab and Shift+Tab, on drafts marked with
// their caret or selection.
import { unified } from "unified";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import {
  type ComposerListEdit,
  composerListIndentEdit,
  composerListNewlineEdit,
  composerListStartEdit,
} from "./composerListEdits";

type EditFor = (
  value: string,
  selectionStart: number,
  selectionEnd: number,
) => ComposerListEdit | null;

/**
 * Apply *editFor* to *draft*, whose selection is marked `[`…`]` or whose caret is `|`, and
 * return the result marked the same way.
 */
function applyEdit(draft: string, editFor: EditFor): string | null {
  const caret = draft.indexOf("|");
  const start = caret >= 0 ? caret : draft.indexOf("[");
  const end = caret >= 0 ? caret : draft.indexOf("]") - 1;
  const value = draft.replace(/[|[\]]/g, "");
  const edit = editFor(value, start, end);
  if (edit === null) return null;
  const next = value.slice(0, edit.start) + edit.text + value.slice(edit.end);
  if (caret >= 0) {
    expect(edit.selectionStart).toBe(edit.selectionEnd);
    return next.slice(0, edit.selectionStart) + "|" + next.slice(edit.selectionStart);
  }
  return (
    next.slice(0, edit.selectionStart) +
    "[" +
    next.slice(edit.selectionStart, edit.selectionEnd) +
    "]" +
    next.slice(edit.selectionEnd)
  );
}

/** Press Tab (or Shift+Tab, when *outdent*) on *draft*. */
function press(draft: string, outdent = false): string | null {
  return applyEdit(draft, (value, start, end) =>
    composerListIndentEdit(value, start, end, outdent),
  );
}

describe("composerListIndentEdit", () => {
  it.each([
    ["bullet under its sibling's text", "  - blah\n  - |", "  - blah\n    - |"],
    ["star bullet", "* one\n* tw|o", "* one\n  * tw|o"],
    ["numbered item, restarting at 1", "  1. one\n  2. two|", "  1. one\n     1. two|"],
    ["parenthesis numbering", "1) one\n2) |", "1) one\n   1) |"],
    ["into an existing child list", "  - a\n    - x\n  - b|", "  - a\n    - x\n    - b|"],
    [
      "continuing a numbered child list",
      "1. a\n   1. x\n   2. y\n2. b|",
      "1. a\n   1. x\n   2. y\n   3. b|",
    ],
    ["past an indented continuation line", "  - a\n    more\n  - b|", "  - a\n    more\n    - b|"],
    ["across a blank line", "  - a\n\n  - b|", "  - a\n\n    - b|"],
    ["a second level", "- a\n  - b\n  - c|", "- a\n  - b\n    - c|"],
    ["with the caret before the marker", "  - a\n|  - b", "  - a\n    - |b"],
    ["tab-indented item, indenting with spaces", "- a\n\t- b\n\t- c|", "- a\n\t- b\n      - c|"],
    ["item whose marker is followed by a tab", "-\ta\n-\tb|", "-\ta\n    -\tb|"],
    ["past a lazy continuation line", "  - a\nIntro\n  - b|", "  - a\nIntro\n    - b|"],
    [
      "item with its children",
      "  - a\n  - b|\n    - c\n      - d\n  - e",
      "  - a\n    - b|\n      - c\n        - d\n  - e",
    ],
    [
      "item with a blank line inside its body",
      "  - a\n  - b|\n\n    more\n\nnext",
      "  - a\n    - b|\n\n      more\n\nnext",
    ],
    ["numbered item whose marker narrows", "1. a\n10. b|\n    - c", "1. a\n   1. b|\n      - c"],
    [
      "item with code, keeping the code's tabs",
      "- a\n- b|\n  ```make\n  all:\n  \techo hi\n  ```",
      "- a\n  - b|\n    ```make\n    all:\n    \techo hi\n    ```",
    ],
    [
      "item whose child holds code",
      "- a\n- b|\n  - c\n    ```\n    \tx\n    ```",
      "- a\n  - b|\n    - c\n      ```\n      \tx\n      ```",
    ],
  ])("nests a %s", (_case, draft, expected) => {
    expect(press(draft)).toBe(expected);
  });

  it.each([
    ["the first item of a list", "  - |"],
    ["the first child under its parent", "- a\n  - |"],
    ["an item after a paragraph", "  - a\n\nIntro\n  - b|"],
    ["a line in a fenced code block", "```text\n- a\n- b|\n```"],
    ["a line in an indented code block", "    - a\n    - b|"],
    ["a line in a code block inside an item", "- a\n  ```\n  - x\n  - y|\n  ```"],
    ["plain text", "hello|"],
    ["a marker without a space", "-|"],
    ["an empty draft", "|"],
  ])("leaves Tab alone on %s", (_case, draft) => {
    expect(press(draft)).toBeNull();
  });

  it.each([
    ["bullet to its parent's level", "  - a\n    - b|", "  - a\n  - b|"],
    ["numbered item, continuing the parent's numbering", "1. a\n   1. x|", "1. a\n2. x|"],
    ["past nested siblings", "- a\n  - x\n    - deep\n  - y|", "- a\n  - x\n    - deep\n- y|"],
    ["a bullet into a numbered parent list", "1. a\n   - b|", "1. a\n2. b|"],
    [
      "bullet whose new marker widens, keeping the bullets left under it",
      "9. a\n   - x|\n   - y",
      "9. a\n10. x|\n    - y",
    ],
    ["tab-indented item", "- a\n\t- b|", "- a\n- b|"],
    ["blank item under a paragraph", "  - a\n    - |", "  - a\n  - |"],
    [
      "item with code, keeping the code's tabs",
      "- a\n  - b|\n    ```make\n    all:\n    \techo hi\n    ```",
      "- a\n- b|\n  ```make\n  all:\n  \techo hi\n  ```",
    ],
    [
      "item with its children",
      "  - a\n    - b|\n      - c\n  - d",
      "  - a\n  - b|\n    - c\n  - d",
    ],
  ])("outdents a %s", (_case, draft, expected) => {
    expect(press(draft, true)).toBe(expected);
  });

  it.each([
    ["a top-level item", "  - a\n  - b|"],
    ["an indented item with no parent", "    - a|"],
    ["an item after a paragraph", "- a\n\nIntro\n  - b|"],
    ["an item short of the numbered item's text", "10. a\n   - b|"],
    ["a line in a fenced code block", "```\n- a\n  - b|\n```"],
    ["plain text", "  indented text|"],
  ])("leaves Shift+Tab alone on %s", (_case, draft) => {
    expect(press(draft, true)).toBeNull();
  });

  it.each([
    ["the list it left", "1. a\n2. b|\n3. c\n4. d", false, "1. a\n   1. b|\n2. c\n3. d"],
    [
      "the list it joined and the list it left",
      "1. a\n   1. x|\n   2. y\n2. b\n3. c",
      true,
      "1. a\n2. x|\n   1. y\n3. b\n4. c",
    ],
    [
      "a later item whose marker widens, moving its child",
      "8. a\n   1. x|\n9. b\n   - c",
      true,
      "8. a\n9. x|\n10. b\n    - c",
    ],
    [
      "the items left under a moved item whose marker widens",
      "9. a\n   1. x|\n   2. y\n   3. z\n10. b",
      true,
      "9. a\n10. x|\n    1. y\n    2. z\n11. b",
    ],
  ])("renumbers %s", (_case, draft, outdent, expected) => {
    expect(press(draft, outdent)).toBe(expected);
  });

  it.each([
    ["the list it left", "1. a\n1. b|\n1. c", false, "1. a\n   1. b|\n1. c"],
    ["the list it joined", "- a\n  1. x\n  1. y\n- b|", false, "- a\n  1. x\n  1. y\n  1. b|"],
    ["the parent's list", "1. a\n   1. x|\n1. b\n1. c", true, "1. a\n1. x|\n1. b\n1. c"],
    [
      "the parent's list, for a selection",
      "1. a\n   1. [x\n   1. y]\n1. b",
      true,
      "1. a\n1. [x\n1. y]\n1. b",
    ],
  ])("keeps the numbering of %s when it's all alike", (_case, draft, outdent, expected) => {
    expect(press(draft, outdent)).toBe(expected);
  });

  it.each([
    ["Tab", false],
    ["Shift+Tab", true],
  ])("parses a selected list a fixed number of times, however long, on %s", (_key, outdent) => {
    const parse = vi.spyOn(Object.getPrototypeOf(unified()), "parse");
    onTestFinished(() => parse.mockRestore());
    const parsesFor = (count: number) => {
      const draft = Array.from({ length: count }, (_, index) => `${index + 1}. step`).join("\n");
      parse.mockClear();
      const edit = composerListIndentEdit(draft, draft.indexOf("\n") + 1, draft.length, outdent);
      expect(edit === null).toBe(outdent);
      return parse.mock.calls.length;
    };
    const few = parsesFor(3);
    expect(few).toBeGreaterThan(0);
    expect(parsesFor(300)).toBe(few);
  });

  it.each([
    ["+ bullet", "+ one\n+ tw|o", "+ one\n  + tw|o"],
    ["mixed bullet under a numbered step", "1. a\n   - x\n   - y|", "1. a\n   - x\n     - y|"],
  ])("nests a %s", (_case, draft, expected) => {
    expect(press(draft)).toBe(expected);
  });

  it("keeps a selection within the item and moves it with the text", () => {
    expect(press("  - a\n  - [pick me]")).toBe("  - a\n    - [pick me]");
  });

  it.each([
    ["sibling items", "- a\n- [b\n- c]", "- a\n  - [b\n  - c]"],
    [
      "items from the list's first, which can't move",
      "1. [a\n2. b\n3. c]",
      "1. [a\n   1. b\n   2. c]",
    ],
    ["a parent and its child once", "- a\n- [b\n  - c]", "- a\n  - [b\n    - c]"],
    [
      "items in separate lists",
      "- a\n- [b\n\ntext\n\n- c\n- d]",
      "- a\n  - [b\n\ntext\n\n- c\n  - d]",
    ],
  ])("indents every selected item: %s", (_case, draft, expected) => {
    expect(press(draft)).toBe(expected);
  });

  it("outdents every selected item, keeping their order", () => {
    expect(press("1. a\n   1. [x\n   2. y]\n2. b", true)).toBe("1. a\n2. [x\n3. y]\n4. b");
  });

  it("leaves the line after a selection ending at its start", () => {
    expect(press("- a\n- [b\n]- c")).toBe("- a\n  - [b\n]- c");
  });

  it("leaves Tab alone on a selection with no item that can move", () => {
    expect(press("[text\n- a]")).toBeNull();
  });
});

/** Press the newline key on *draft*. */
function newline(draft: string): string | null {
  return applyEdit(draft, composerListNewlineEdit);
}

describe("composerListNewlineEdit", () => {
  it.each([
    ["a bullet", "  - a|", "  - a\n  - |"],
    ["a + bullet", "+ a|", "+ a\n+ |"],
    ["a numbered item", "  9. a|", "  9. a\n  10. |"],
    ["text after the caret into the new item", "- a|b", "- a\n- |b"],
    ["a numbered item, renumbering the rest", "1. a|\n2. b\n3. c", "1. a\n2. |\n3. b\n4. c"],
    ["a list numbered all alike", "1. a|\n1. b", "1. a\n1. |\n1. b"],
  ])("continues %s", (_case, draft, expected) => {
    expect(newline(draft)).toBe(expected);
  });

  it.each([
    [
      "a nested bullet into its numbered parent's list",
      "1. a\n   - x\n   - |",
      "1. a\n   - x\n2. |",
    ],
    ["a nested bullet a level", "- a\n  - b\n    - |", "- a\n  - b\n  - |"],
    ["a nested bullet past a widening number", "9. a\n   - |\n   - y", "9. a\n10. |\n    - y"],
  ])("moves an empty item out: %s", (_case, draft, expected) => {
    expect(newline(draft)).toBe(expected);
  });

  it("ends the list on an empty top-level item", () => {
    expect(newline("  - a\n  - |")).toBe("  - a\n|");
  });

  it("keeps the marker before a selected item's text", () => {
    expect(newline("- [selected text]")).toBe("- \n- []");
  });

  it.each([
    ["plain text", "text|"],
    ["an item in a fenced code block", "```\n- a|\n```"],
    ["an empty item in a fenced code block", "```\n- a\n- |\n```"],
    ["an item in an indented code block", "    1. a|"],
  ])("leaves %s alone", (_case, draft) => {
    expect(newline(draft)).toBeNull();
  });
});

/** Press Space on *draft*. */
function space(draft: string): string | null {
  return applyEdit(draft, composerListStartEdit);
}

describe("composerListStartEdit", () => {
  it.each([
    ["a bullet at the start of a line", "-|", "  - |"],
    ["a + bullet", "+|", "  + |"],
    ["a numbered marker", "1.|", "  1. |"],
    ["a marker after typed indentation", "1. a\n   -|", "1. a\n   - |"],
  ])("starts an item from %s", (_case, draft, expected) => {
    expect(space(draft)).toBe(expected);
  });

  it.each([
    ["a nested numbered item to a bullet", "1. a\n   1. -|", "1. a\n   - |"],
    ["a bullet to a numbered item", "  - 1.|", "  1. |"],
  ])("swaps the marker of an empty item: %s", (_case, draft, expected) => {
    expect(space(draft)).toBe(expected);
  });

  it.each([
    ["a marker after an item's text", "- a -|"],
    ["a marker after other text", "Step 1.|"],
    ["an empty item with text after the caret", "- -|x"],
    ["a marker in a fenced code block", "```\n-|\n```"],
  ])("leaves Space alone on %s", (_case, draft) => {
    expect(space(draft)).toBeNull();
  });
});
