import { describe, expect, it } from "vitest";
import { composerListIndentEdit } from "./composerListIndent";

/** Apply Tab (or Shift+Tab) with the caret at `|` and return the text with the caret marked. */
function press(draft: string, outdent = false): string | null {
  const caret = draft.indexOf("|");
  expect(caret).toBe(draft.lastIndexOf("|"));
  const value = draft.slice(0, caret) + draft.slice(caret + 1);
  const edit = composerListIndentEdit(value, caret, caret, outdent);
  if (edit === null) return null;
  const next = value.slice(0, edit.start) + edit.text + value.slice(edit.end);
  expect(edit.selectionStart).toBe(edit.selectionEnd);
  return next.slice(0, edit.selectionStart) + "|" + next.slice(edit.selectionStart);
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
    ["blank item under a paragraph", "  - a\n  - |", "  - a\n    - |"],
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

  it("keeps a selection within the item and moves it with the text", () => {
    const value = "  - a\n  - pick me";
    const edit = composerListIndentEdit(value, value.indexOf("pick"), value.length, false);
    expect(edit).toMatchObject({ text: "    -", selectionStart: 12, selectionEnd: 19 });
  });

  it("leaves a selection across lines alone", () => {
    const value = "  - a\n  - b";
    expect(composerListIndentEdit(value, 4, value.length, false)).toBeNull();
  });
});
