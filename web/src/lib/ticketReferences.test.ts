import { describe, expect, it } from "vitest";

import {
  findTicketReferences,
  inlineCodeTicketNumber,
  parseTicketReferenceTitle,
  remarkTicketReferences,
} from "./ticketReferences";

const numbers = (text: string) => findTicketReferences(text).map((match) => match.number);

describe("findTicketReferences", () => {
  it("finds ticket numbers standing on their own, with their positions", () => {
    expect(findTicketReferences("See T-856.")).toEqual([{ start: 4, end: 9, number: 856 }]);
    expect(numbers("T-1 and T-22, then (T-333): T-4444!")).toEqual([1, 22, 333, 4444]);
    expect(numbers("T-12\nT-13")).toEqual([12, 13]);
  });

  it("leaves numbers that are part of a longer word, path or address", () => {
    for (const text of [
      "PT-1",
      "ABT-12",
      "_T-3",
      "x-T-4",
      "/T-5",
      "example.com/tickets/T-6",
      "build.T-7",
      "a@T-8",
      "#T-9",
      "?id=T-10",
      "a&T-11",
    ])
      expect(numbers(text), text).toEqual([]);
  });

  it("leaves numbers followed by more of a word, a path or a decimal", () => {
    for (const text of ["T-12a", "T-12_b", "T-12-3", "T-12/x", "T-1.5"])
      expect(numbers(text), text).toEqual([]);
    // Sentence punctuation after a number is fine.
    expect(numbers("Done in T-12. Next: T-13, T-14; T-15?")).toEqual([12, 13, 14, 15]);
  });

  it("needs a capital T and a number with no leading zero", () => {
    expect(numbers("t-12 T-0 T-012 T- T-x")).toEqual([]);
  });
});

describe("inlineCodeTicketNumber", () => {
  it("takes a code span that is only a ticket number", () => {
    expect(inlineCodeTicketNumber("T-856")).toBe(856);
    expect(inlineCodeTicketNumber(" T-856 ")).toBe(856);
  });

  it("leaves code that only mentions one", () => {
    expect(inlineCodeTicketNumber("git log T-856")).toBeNull();
    expect(inlineCodeTicketNumber("T-1 T-2")).toBeNull();
    expect(inlineCodeTicketNumber("PT-1")).toBeNull();
  });
});

describe("parseTicketReferenceTitle", () => {
  it("reads the number from a linked ticket's title, and nothing else", () => {
    expect(parseTicketReferenceTitle("omnigent:ticket:412")).toBe(412);
    expect(parseTicketReferenceTitle("omnigent:ticket:0")).toBeNull();
    expect(parseTicketReferenceTitle("omnigent:ticket:12x")).toBeNull();
    expect(parseTicketReferenceTitle("Ticket 412")).toBeNull();
    expect(parseTicketReferenceTitle(undefined)).toBeNull();
  });
});

interface Node {
  type: string;
  value?: string;
  url?: string;
  title?: string;
  children?: Node[];
}

function linked(tree: Node): Node {
  remarkTicketReferences()(tree);
  return tree;
}

describe("remarkTicketReferences", () => {
  it("links numbers in prose and in a code span that is only a number", () => {
    const tree = linked({
      type: "root",
      children: [
        {
          type: "paragraph",
          children: [
            { type: "text", value: "Blocked by T-856 and " },
            { type: "inlineCode", value: "T-12" },
            { type: "text", value: "." },
          ],
        },
      ],
    });
    expect(tree.children![0].children).toEqual([
      { type: "text", value: "Blocked by " },
      {
        type: "link",
        url: "/tickets/T-856",
        title: "omnigent:ticket:856",
        children: [{ type: "text", value: "T-856" }],
      },
      { type: "text", value: " and " },
      {
        type: "link",
        url: "/tickets/T-12",
        title: "omnigent:ticket:12",
        children: [{ type: "inlineCode", value: "T-12" }],
      },
      { type: "text", value: "." },
    ]);
  });

  it("links inside emphasis and lists, but not inside links, code blocks or HTML", () => {
    const strong: Node = { type: "strong", children: [{ type: "text", value: "T-3" }] };
    const link: Node = {
      type: "link",
      url: "https://example.com/T-4",
      children: [{ type: "text", value: "T-4" }],
    };
    const code: Node = { type: "code", value: "T-5" };
    const html: Node = { type: "html", value: "<b>T-6</b>" };
    const tree = linked({
      type: "root",
      children: [
        { type: "list", children: [{ type: "paragraph", children: [strong, link] }] },
        code,
        html,
      ],
    });
    expect(strong.children![0]).toMatchObject({ type: "link", url: "/tickets/T-3" });
    expect(link.children).toEqual([{ type: "text", value: "T-4" }]);
    expect(tree.children![1]).toEqual({ type: "code", value: "T-5" });
    expect(tree.children![2]).toEqual({ type: "html", value: "<b>T-6</b>" });
  });
});
