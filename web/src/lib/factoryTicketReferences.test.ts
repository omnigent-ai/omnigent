// Guards ticket reference boundaries and Markdown regions that must stay untouched.
import { describe, expect, it } from "vitest";
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { remarkFactoryTicketReferences, ticketReferenceFromHref } from "./factoryTicketReferences";

interface Node {
  type: string;
  url?: string;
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
    ["see T-5.", ["T-5"]],
    ["<code>T-5</code> T-6", ["T-6"]],
    ['<a href="https://example.com">T-5</a> T-6', ["T-6"]],
    ["<kbd>T-5</kbd> T-6", ["T-6"]],
    ["<samp>T-5</samp> T-6", ["T-6"]],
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
});
