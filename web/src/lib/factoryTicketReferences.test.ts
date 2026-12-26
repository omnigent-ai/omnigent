// Guards ticket reference boundaries and Markdown regions that must stay untouched.
import { describe, expect, it } from "vitest";
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { remarkFactoryTicketReferences, ticketReferenceFromHref } from "./factoryTicketReferences";

interface Node {
  type: string;
  url?: string;
  value?: string;
  children?: Node[];
}

describe("Factory ticket references", () => {
  it.each<[string, string[]]>([
    ["T-5, (T-12)!", ["T-5", "T-12"]],
    ["XT-5 T-05 T-0 T-5a a_T-5 T-5_a", []],
    ["T-999999999999999 T-1000000000000000", ["T-999999999999999"]],
    ["`T-5` and T-6", ["T-6"]],
    ["```text\nT-5\n```\nT-6", ["T-6"]],
    ["https://example.com/T-5 and T-6", ["T-6"]],
    ["ftp://example.com/T-5 and T-6", ["T-6"]],
    ["example.com/T-5 and T-6", ["T-6"]],
    ["example.com?q=T-5 and T-6", ["T-6"]],
    ["example.com#T-5 and T-6", ["T-6"]],
    ["example.com:8080?x=T-5 and T-6", ["T-6"]],
    ["see example.com. T-5", ["T-5"]],
    ["ver 1.2?T-5", ["T-5"]],
    ["v2.0#T-5", ["T-5"]],
    ["1.2.3/T-5", ["T-5"]],
    ["10.0.0.1:8080/T-5", []],
    ["localhost:3000/T-5", []],
    ["localhost/T-5?x", []],
    ["<code>T-5</code> T-6", ["T-6"]],
    ['<a href="https://example.com">T-5</a> T-6', ["T-6"]],
    ["<kbd>T-5</kbd> <samp>T-6</samp> <pre>T-7</pre> T-8", ["T-8"]],
    ["[T-5](https://example.com/T-6) T-7", ["T-7"]],
    ["[T-5][docs]\n\n[docs]: https://example.com", []],
  ])("matches only prose references in %s", (markdown, expected) => {
    const processor = unified().use(remarkParse).use(remarkGfm).use(remarkFactoryTicketReferences);
    const tree = processor.runSync(processor.parse(markdown));
    const references: string[] = [];
    const visit = (node: Node) => {
      const reference = ticketReferenceFromHref(node.url);
      if (reference) references.push(reference);
      node.children?.forEach(visit);
    };
    visit(tree);
    expect(references).toEqual(expected);
  });

  it("keeps opaque HTML scanning within budget for repeated unfinished openers", () => {
    const children: Node[] = [
      { type: "html", value: '<a "<a title="x'.repeat(20_000) },
      { type: "text", value: "T-5" },
    ];
    const tree: Node = { type: "root", children: structuredClone(children) };
    const start = performance.now();
    remarkFactoryTicketReferences()(tree);
    expect(performance.now() - start).toBeLessThan(1000);
    expect(tree.children).toEqual(children);
  });

  it.each<[string, string, number]>([
    ["dotted with ticket", `${"a.".repeat(40_000)}T-5.${"a.".repeat(40_000)}`, 1],
    ["alphanumeric with ticket", `${"a".repeat(80_000)}.T-5.${"a".repeat(80_000)}`, 1],
    ["many references and URLs", "T-5 example.com/x ".repeat(20_000), 20_000],
    ["rejected hosts before a URL", `${"1.2/".repeat(20_000)}https://x.com/T-5`, 0],
    ["a rejected host before a www URL", "ver 1.2/www.example.com/T-5", 0],
  ])("keeps the URL scan within budget for %s text", (name, value, count) => {
    const tree: Node & { children: Node[] } = { type: "root", children: [{ type: "text", value }] };
    const start = performance.now();
    remarkFactoryTicketReferences()(tree);
    const duration = performance.now() - start;
    // Shared CI hosts need headroom; pathological scans still take seconds.
    expect(duration, `${name}: ${duration.toFixed(2)} ms`).toBeLessThan(1000);
    expect(
      tree.children
        .filter((node) => node.type === "link")
        .map((node) => ticketReferenceFromHref(node.url)),
    ).toEqual(Array(count).fill("T-5"));
    expect(
      tree.children
        .map((node) => (node.type === "link" ? node.children?.[0]?.value : node.value))
        .join(""),
    ).toBe(value);
  });
});
