// Guards parser safety bounds and long-link exemptions, including project long-token opt-in.
import { describe, expect, it } from "vitest";
import { normalizeExplicitMathDelimiters } from "@/components/ai-elements/mathMarkdown";
import { isPathologicalText } from "./ChatMarkdown";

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

  it.each([
    ["math beside a long token", "$$x$$"],
    ["delimiter flood beside a long token", "*x ".repeat(2001)],
    ["201 link tails beside a long token", "[x](https://example.com) ".repeat(201)],
    ["over 50K with a long token", "word ".repeat(10001)],
  ])("keeps project fallback for %s", (_label, tail) => {
    const longToken = "a".repeat(6000);
    // Project viewers supply their own size bound; long tokens still need the 50K parser cap.
    const options = { allowLongTokens: true, maxLength: Number.POSITIVE_INFINITY };
    expect(isPathologicalText(longToken, options)).toBe(false);
    expect(isPathologicalText(`${longToken}\n\n${tail}`, options)).toBe(true);
  });

  it("applies a caller's total-length bound in place of the default", () => {
    const prose = "Confirm each item before claiming readiness. ".repeat(1_200);

    expect(isPathologicalText(prose)).toBe(true);
    expect(isPathologicalText(prose, { maxLength: 1_000_000 })).toBe(false);
    expect(isPathologicalText(prose, { maxLength: prose.length - 1 })).toBe(true);
    expect(isPathologicalText(`${prose}\n\n${longUrl}`, { maxLength: 1_000_000 })).toBe(true);
  });
});
