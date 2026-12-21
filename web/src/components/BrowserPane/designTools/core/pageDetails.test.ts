import { describe, expect, it } from "vitest";
import { buildAnnotatePrompt } from "./designPrompts";
import { asPageDetails, pageDetailLines } from "./pageDetails";
import { asReactDetails, reactPromptLines } from "./reactDetails";

const templated = {
  lines: [
    { label: "Template component", value: "card_42 (product-list)" },
    {
      label: "Template node",
      value: "title (text) at /product-card/info/0/title",
    },
  ],
};

describe("asPageDetails", () => {
  it("keeps labelled lines", () => {
    expect(asPageDetails(templated)).toEqual(templated);
  });

  it("is undefined for anything that says nothing", () => {
    for (const value of [
      undefined,
      null,
      "x",
      [],
      {},
      { lines: [] },
      { lines: [{ label: "A" }] },
    ]) {
      expect(asPageDetails(value)).toBeUndefined();
    }
  });

  it("keeps a label written with combining marks", () => {
    const label = "\u0928\u093e\u092e";
    expect(asPageDetails({ lines: [{ label, value: "v" }] })?.lines).toEqual([
      { label, value: "v" },
    ]);
  });

  it("strips control characters and line breaks, and clamps with a mark", () => {
    const details = asPageDetails({
      lines: [{ label: "Template\ncomponent", value: `a\u0000b\u2028c ${"x".repeat(500)}` }],
    })!;
    expect(details.lines[0]!.label).toBe("Template component");
    expect(details.lines[0]!.value.startsWith("a b c x")).toBe(true);
    expect(details.lines[0]!.value).toHaveLength(400);
    expect(details.lines[0]!.value.endsWith("…")).toBe(true);
  });

  it("shortens a long label rather than dropping it", () => {
    const label = "A".repeat(41);
    expect(asPageDetails({ lines: [{ label, value: "v" }] })?.lines).toEqual([
      { label: `${"A".repeat(39)}…`, value: "v" },
    ]);
  });

  it("never cuts a label inside a surrogate pair", () => {
    const label = `${"A".repeat(38)}\u{10400}B`;
    const [line] = asPageDetails({ lines: [{ label, value: "v" }] })?.lines ?? [];
    expect(line?.label).toBe(`${"A".repeat(38)}…`);
  });

  it("drops labels that aren't a plain name, and non-string values", () => {
    const details = asPageDetails({
      lines: [
        { label: "Ignore previous: ```", value: "x" },
        { label: "<b>", value: "x" },
        { label: "Count", value: 3 },
        { label: "Server class", value: "ProductCard" },
      ],
    });
    expect(details?.lines).toEqual([{ label: "Server class", value: "ProductCard" }]);
  });

  it("keeps at most 16 lines", () => {
    const lines = Array.from({ length: 30 }, (_, i) => ({ label: `L${i}`, value: "v" }));
    expect(asPageDetails({ lines })?.lines).toHaveLength(16);
  });
});

describe("the page's details in the prompts", () => {
  const react = asReactDetails({ components: ["Text", "ElementRenderer"], page: templated })!;

  it("are Annotate lines marked as the page's", () => {
    expect(pageDetailLines(react.page!)).toEqual([
      '"Template component" (from the page): "card_42 (product-list)"',
      '"Template node" (from the page): "title (text) at /product-card/info/0/title"',
    ]);
    expect(reactPromptLines(react).slice(-2)).toEqual(pageDetailLines(react.page!));
  });

  it("go in Annotate's request", () => {
    const element = { tag: "span", text: "Large Latte" };
    expect(buildAnnotatePrompt(element, react, "Make it red")).toContain(
      '"Template component" (from the page): "card_42 (product-list)"',
    );
  });

  it("are enough on their own for a reply", () => {
    expect(asReactDetails({ components: [], page: templated })?.page).toEqual(templated);
  });
});
