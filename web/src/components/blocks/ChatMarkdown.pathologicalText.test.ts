import { describe, expect, it } from "vitest";
import { normalizeExplicitMathDelimiters } from "@/components/ai-elements/mathMarkdown";
import { guardedTextPieces, isPathologicalText, withReferenceDefinitions } from "./ChatMarkdown";

// The renderer checks the text it is about to render, which has TeX delimiters rewritten to `$$`.
const isPathological = (text: string) => isPathologicalText(normalizeExplicitMathDelimiters(text));

// ~9K chars, percent-encoded, so the URL alone is one unbroken run past the limit.
const longUrl = `https://tool.example.com/alerts/backtest?alert_name=SomeAlert&expr=${"sum%28rate%28x%5B5m%5D%29%29%20%3E%200%20".repeat(220)}&for=2m&run=true`;
const rawQueryUrl = `https://tool.example.com/graph?g0.expr=${"sum(rate(x[5m]))%20%3E%200%20or%20".repeat(260)}&g0.tab=0`;
// 24 chars each, so 200 of them stay one run under the 5,000-char limit.
const tinyLinks = (count: number) => "[a](https://example.com)".repeat(count);

describe("isPathologicalText", () => {
  it.each([
    ["a link with a title", `[x](${longUrl} "Backtest")`],
    ["a link with an angle-bracket destination", `[x](<${longUrl}>)`],
    ["two long links", `[A](${longUrl}) and [B](${longUrl})`],
    ["a link with unencoded brackets and parens", `[x](${rawQueryUrl})`],
    ["a long link beside 199 tiny ones (200 link tails)", `[x](${longUrl}) ${tinyLinks(199)}`],
    [
      "a long link beside a code block with a TeX escape",
      `\`\`\`\n/\\(x\\)/\n\`\`\`\n\n[x](${longUrl})`,
    ],
  ])("lets %s render", (_label, text) => {
    expect(isPathological(text)).toBe(false);
  });

  it.each([
    ["a bare long URL", longUrl],
    ["an angle-bracket autolink", `<${longUrl}>`],
    ["a long non-http(s) link", `[x](file:///${"a".repeat(10_000)})`],
    ["an image with a long data URL", `![x](data:image/png;base64,${"A".repeat(10_000)})`],
    [
      "a link wrapping an image with a long data URL",
      `[![x](data:image/png;base64,${"A".repeat(10_000)})](https://example.com)`,
    ],
    ["a reference link with a long definition", `[x][ref]\n\n[ref]: ${longUrl}`],
    ["a link whose text is a long run", `[${"B".repeat(10_000)}](https://example.com)`],
    ["a link in a code span", `\`[a](${longUrl})\``],
    ["a link inside link text", `[[a](https://example.com)](${longUrl})`],
    ["link syntax that an entity breaks", `&#91;a](${longUrl})`],
    ["an unfinished long link", `[x](${longUrl}`],
    ["a long link with empty text", `[](${longUrl})`],
    ["a link inside $$ math", `$$[a](${longUrl})$$`],
    ["a link inside \\( \\) math", `\\([a](${longUrl})\\)`],
    ["link syntax after \\[, which opens math", `\\[a](${longUrl})`],
    ["an emphasis flood beside a long link", `[x](${longUrl})\n\n${"*a".repeat(2_001)}`],
    ["a long link beside 200 tiny ones (201 link tails)", `[x](${longUrl}) ${tinyLinks(200)}`],
  ])("falls back for %s", (_label, text) => {
    expect(isPathological(text)).toBe(true);
  });
});

describe("guardedTextPieces", () => {
  const pieces = (text: string) => guardedTextPieces(normalizeExplicitMathDelimiters(text));
  const wideLine = "=".repeat(6_000);

  it("renders a message whose long URL only fills an href as one document", () => {
    expect(pieces(`Alerts:\n\n1. [x](${longUrl})\n\nDone.`)).toBeNull();
  });

  it("splits a long report into markdown pieces within the size limit", () => {
    const text =
      `### Finding\n\n${"The retry budget is spent before the queue drains. ".repeat(20)}\n\n`.repeat(
        120,
      );
    const result = pieces(text)!;

    expect(result.length).toBeGreaterThan(1);
    expect(result.every((piece) => !piece.plain && piece.text.length <= 50_000)).toBe(true);
    expect(result.map((piece) => piece.text).join("")).toBe(text);
  });

  it("keeps only the block with a long unbroken run plain", () => {
    const wideBlock = `\`\`\`text\n${wideLine}\n\`\`\`\n\n`;
    expect(pieces(`### Before\n\nIntro.\n\n${wideBlock}### After`)).toEqual([
      { text: "### Before\n\nIntro.\n\n", plain: false },
      { text: wideBlock, plain: true },
      { text: "### After", plain: false },
    ]);
  });

  // Each half fits a markdown piece, so only an uncut block goes over the limit.
  const half = "word ".repeat(6_000);
  it.each([
    ["a code fence", `\`\`\`text\n${half}\n\n${half}\n\`\`\``],
    ["display math", `$$\n${half}\n\n${half}\n$$`],
    ["an HTML block", `<details>\n<summary>Log</summary>\n\n${half}\n\n${half}\n\n</details>`],
    ["an indented list continuation", `1. ${half}\n\n   ${half}`],
  ])("does not cut inside %s", (_label, block) => {
    expect(pieces(`${block}\n\nAfter.`)).toEqual([
      { text: `${block}\n\n`, plain: true },
      { text: "After.", plain: false },
    ]);
  });

  it.each([
    ["a fence", "```html\n</div>\n```"],
    ["inline code", "`</div>`"],
  ])("still splits after an unclosed HTML tag whose closing tag is only in %s", (_label, code) => {
    const result = pieces(`<div>\n\n${half}\n\n${half}\n\n${code}`)!;

    expect(result.length).toBeGreaterThan(1);
    expect(result.every((piece) => !piece.plain)).toBe(true);
  });

  // The cut misjudges these: an unclosed <pre> runs to the end, and a backtick
  // fence with a backtick in its info string is not a fence.
  it.each([
    ["an unclosed <pre>", `<pre>\n\n[x](${longUrl})`],
    ["an invalid fence opener", `\`\`\`x\`y\n\n\`\`\`\n\n[x](${longUrl})\n\n\`\`\``],
  ])("renders no markdown piece the guard rejects after %s", (_label, opening) => {
    const text = `${opening}\n\n${half}\n\n${half}`;
    const markdown = (pieces(text) ?? [{ text, plain: false }]).filter((piece) => !piece.plain);

    expect(markdown.map((piece) => isPathological(piece.text))).not.toContain(true);
  });

  it.each([
    ["inline code", "`$$` is a literal delimiter."],
    ["an escaped dollar", "\\$$ is a literal delimiter."],
    ["inline math", "Inline $$x$$ and an unclosed $$y."],
  ])("still splits a report whose $$ in %s opens no display math", (_label, opening) => {
    const report = `### Finding\n\n${"A normal sentence. ".repeat(60)}\n\n`.repeat(60);
    const result = pieces(`${opening}\n\n${report}`)!;

    expect(result.length).toBeGreaterThan(1);
    expect(result.every((piece) => !piece.plain)).toBe(true);
  });

  it("keeps a long report with footnotes whole", () => {
    const text = `Claim[^1].\n\n${half}\n\n${half}\n\n[^1]: Source.`;
    expect(pieces(text)).toEqual([{ text, plain: true }]);
  });

  it("separates a long link from math it must not be parsed with", () => {
    expect(pieces(`$$x$$\n\n[x](${longUrl})\n\n${half}\n\n${half}`)).toEqual([
      { text: "$$x$$\n\n", plain: false },
      { text: `[x](${longUrl})\n\n`, plain: false },
      { text: `${half}\n\n`, plain: false },
      { text: half, plain: false },
    ]);
  });

  it("keeps the long runs of a message under the size limit plain once it fails as a whole", () => {
    expect(pieces(`$$x$$\n\n[x](${longUrl})`)).toEqual([
      { text: "$$x$$\n\n", plain: false },
      { text: `[x](${longUrl})`, plain: true },
    ]);
  });

  it("checks long runs only as far as one whole message would", () => {
    const longLinks = Array.from({ length: 7 }, () => `[x](${longUrl})`).join("\n\n");
    expect(pieces(longLinks)!.map((piece) => piece.plain)).toEqual([
      ...Array<boolean>(5).fill(false),
      true,
      true,
    ]);
  });

  it("keeps a message over the display cap as one plain piece", () => {
    const text = "Some short prose.\n\n".repeat(12_000);
    expect(pieces(text)).toEqual([{ text, plain: true }]);
  });
});

describe("withReferenceDefinitions", () => {
  const definition = "[docs]: https://example.com/docs";

  it("gives every markdown piece the definitions and leaves plain pieces unchanged", () => {
    expect(
      withReferenceDefinitions([
        { text: "See [docs].\n\n", plain: false },
        { text: "=".repeat(6_000), plain: true },
        { text: `Done.\n\n${definition}`, plain: false },
      ]),
    ).toEqual([
      `See [docs].\n\n\n\n${definition}`,
      "=".repeat(6_000),
      `Done.\n\n${definition}\n\n${definition}`,
    ]);
  });

  it("has room in every piece of a long report for its definitions", () => {
    const report =
      `### Finding\n\n${"The retry budget is spent before the queue drains. ".repeat(20)}\n\n`.repeat(
        120,
      );
    // Longer than any block, so a piece packed to the limit has no room for them.
    const definitions = Array.from(
      { length: 40 },
      (_, index) => `[ref${index}]: https://example.com/${index}`,
    ).join("\n");
    const texts = withReferenceDefinitions(guardedTextPieces(`${report}${definitions}`)!);

    expect(texts.length).toBeGreaterThan(1);
    expect(texts.every((text) => text.endsWith(`\n\n${definitions}`))).toBe(true);
  });

  it("ignores a definition in a code fence", () => {
    const texts = ["See [docs].\n\n", `\`\`\`\n${definition}\n\`\`\``];
    expect(withReferenceDefinitions(texts.map((text) => ({ text, plain: false })))).toEqual(texts);
  });

  it("keeps a last piece that ends inside an open fence unchanged", () => {
    expect(
      withReferenceDefinitions([
        { text: `${definition}\n\n`, plain: false },
        { text: "```text\nstill streaming", plain: false },
      ]),
    ).toEqual([`${definition}\n\n\n\n${definition}`, "```text\nstill streaming"]);
  });
});
