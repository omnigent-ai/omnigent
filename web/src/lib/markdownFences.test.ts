// Guards how the chat finds fenced blocks, so the composer and the renderer agree.
import { describe, expect, it } from "vitest";
import { scanCodeFences } from "./markdownFences";

describe("scanCodeFences", () => {
  it("reads each closed block's language and body, and whether it ends the text", () => {
    const text = [
      "Intro",
      "```Factory-Question extra words",
      "Question: Who?",
      "```",
      "Between",
      "~~~~",
      "```not a close",
      "~~~~",
      "",
      "  ",
    ].join("\n");
    expect(scanCodeFences(text)).toEqual({
      fences: [
        { language: "factory-question", body: "Question: Who?", endsText: false },
        { language: "", body: "```not a close", endsText: true },
      ],
      open: false,
    });
  });

  it("takes the opening fence's indent off the body", () => {
    expect(scanCodeFences("   ```json\n   {}\n     x\n  ```").fences).toEqual([
      { language: "json", body: "{}\n  x", endsText: true },
    ]);
  });

  it("closes only on a fence at least as long, with nothing after it", () => {
    const { fences, open } = scanCodeFences("````md\n```\n```` trailing\n````");
    expect(fences).toEqual([{ language: "md", body: "```\n```` trailing", endsText: true }]);
    expect(open).toBe(false);
    // A nonbreaking space isn't a space or tab, so that line stays inside the block.
    expect(scanCodeFences("```text\n```\u00a0\nQuestion: Who?\n```").fences).toEqual([
      { language: "text", body: "```\u00a0\nQuestion: Who?", endsText: true },
    ]);
    expect(scanCodeFences("```\r\nA\r\n``` \r\n").open).toBe(false);
  });

  it("takes a backtick line whose info string has a backtick as inline code, not a fence", () => {
    const text = "```js``` is inline\n```factory-question\nQuestion: Who?\n```";
    expect(scanCodeFences(text)).toEqual({
      fences: [{ language: "factory-question", body: "Question: Who?", endsText: true }],
      open: false,
    });
    expect(scanCodeFences("~~~ a`b\nx\n~~~").fences).toEqual([
      { language: "a`b", body: "x", endsText: true },
    ]);
  });

  it("leaves an unclosed block out, and says the text ends inside it", () => {
    expect(scanCodeFences("Text\n```factory-question\nQuestion: Who?")).toEqual({
      fences: [],
      open: true,
    });
  });

  it("doesn't count text after the last block as blank", () => {
    expect(scanCodeFences("```\nA\n```\nThanks!").fences[0]?.endsText).toBe(false);
  });
});
