import { describe, expect, it } from "vitest";
import { markdownExcerpt } from "./FactoryTicketMarkdown";

const lines = (count: number, make: (index: number) => string) =>
  Array.from({ length: count }, (_, index) => make(index + 1)).join("\n");

describe("long ticket text excerpts", () => {
  it("shows short text whole", () => {
    expect(markdownExcerpt("Fixed in **two** places.")).toBeNull();
    expect(markdownExcerpt(lines(12, (index) => `Line ${index}`))).toBeNull();
  });

  it("keeps the leading whole blocks that fit", () => {
    const body = lines(10, (index) => `Paragraph ${index}.\n`);
    expect(markdownExcerpt(body)).toEqual({
      text: "Paragraph 1.\n\nParagraph 2.\n\nParagraph 3.\n\nParagraph 4.",
      markdown: true,
    });
  });

  it("cuts a long first block to its leading lines, still as Markdown", () => {
    const list = lines(14, (index) => `- Step ${index}`);
    expect(markdownExcerpt(list)).toEqual({
      text: lines(8, (index) => `- Step ${index}`),
      markdown: true,
    });
  });

  it("doesn't stop at a heading or lead-in that introduces what was cut", () => {
    const body = `Changes:\n\n${lines(14, (index) => `- Change ${index}`)}`;
    const excerpt = markdownExcerpt(body);
    expect(excerpt?.markdown).toBe(true);
    expect(excerpt?.text.startsWith("Changes:\n\n- Change 1\n")).toBe(true);
    expect(markdownExcerpt(`## Plan\n\n${"word ".repeat(200)}`)?.text).not.toBe("## Plan");
  });

  it("clips one long paragraph at a word as plain text, so a cut leaves no markup", () => {
    const excerpt = markdownExcerpt(`${"**bold** word ".repeat(60)}[a link](https://example.com)`);
    expect(excerpt?.markdown).toBe(false);
    expect(excerpt?.text.endsWith("…")).toBe(true);
    expect(excerpt?.text).not.toContain("**");
    expect(excerpt!.text.length).toBeLessThanOrEqual(601);
  });

  it.each([
    ["a backtick fence", ["```ini", "[section]: value", "```"]],
    ["a tilde line inside a backtick fence", ["```ini", "~~~", "[section]: value", "```"]],
    ["a shorter fence inside a longer one", ["````md", "```", "[section]: value", "```", "````"]],
  ])("reads a bracketed line in %s as code, not as a link definition", (_name, fence) => {
    const code = fence.join("\n");
    const body = `${code}\n\n${lines(12, (index) => `Note ${index}.\n`)}`;
    const excerpt = markdownExcerpt(body);
    expect(excerpt?.markdown).toBe(true);
    expect(excerpt?.text.startsWith(code)).toBe(true);
  });

  it("previews text that defines links as plain text, without the definitions", () => {
    const body = `${lines(13, (index) => `See [the notes][${index}].`)}\n\n[1]: https://example.com/notes`;
    const excerpt = markdownExcerpt(body);
    expect(excerpt?.markdown).toBe(false);
    expect(excerpt?.text).not.toContain("https://example.com");
    expect(excerpt?.text).toContain("See the notes");
  });
});
