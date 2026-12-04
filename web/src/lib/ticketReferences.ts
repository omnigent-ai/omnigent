import { createContext, useContext } from "react";

import { ticketNumberLabel, ticketNumberPath } from "@/lib/projectTicketsApi";

/** A ticket number written in text, such as `T-856`, and where it sits. */
export interface TicketReferenceMatch {
  start: number;
  end: number;
  number: number;
}

// `T-` and digits standing on their own. Not inside a longer word, path or address
// such as `PT-1`, `/T-12`, `x.T-3` or `a@T-4`, and not followed by more of a word or
// a decimal, as in `T-12a`, `T-12-b` or `T-1.5`.
const TICKET_REFERENCE =
  /(?<![\p{L}\p{N}_\-/.@#=&?~+%\\])T-([1-9][0-9]{0,14})(?![\p{L}\p{N}_\-/]|\.[0-9])/gu;

/** Every ticket number in *text*, in order. */
export function findTicketReferences(text: string): TicketReferenceMatch[] {
  if (!text.includes("T-")) return [];
  return [...text.matchAll(TICKET_REFERENCE)].map((match) => ({
    start: match.index,
    end: match.index + match[0].length,
    number: Number(match[1]),
  }));
}

/** The number when an inline code span is nothing but a ticket number, like `T-856`. */
export function inlineCodeTicketNumber(code: string): number | null {
  const found = findTicketReferences(code.trim());
  return found.length === 1 && found[0].start === 0 && found[0].end === code.trim().length
    ? found[0].number
    : null;
}

// A linked ticket number carries this title, so the markdown link renderer can tell it
// from a link someone wrote, and finds its number without trusting the href.
const TICKET_REFERENCE_TITLE_PREFIX = "omnigent:ticket:";

/** The ticket number a markdown link's title marks it as, else null. */
export function parseTicketReferenceTitle(title: unknown): number | null {
  if (typeof title !== "string" || !title.startsWith(TICKET_REFERENCE_TITLE_PREFIX)) return null;
  const digits = title.slice(TICKET_REFERENCE_TITLE_PREFIX.length);
  return /^[1-9][0-9]{0,14}$/.test(digits) ? Number(digits) : null;
}

interface MarkdownNode {
  type: string;
  value?: string;
  url?: string;
  title?: string | null;
  children?: MarkdownNode[];
}

// Nodes whose text must stay as written: links already lead somewhere, and code,
// math and raw HTML aren't prose.
const UNLINKED_NODES = new Set([
  "link",
  "linkReference",
  "definition",
  "code",
  "html",
  "math",
  "inlineMath",
]);

function ticketLink(number: number, children: MarkdownNode[]): MarkdownNode {
  return {
    type: "link",
    url: ticketNumberPath(number),
    title: `${TICKET_REFERENCE_TITLE_PREFIX}${number}`,
    children,
  };
}

function linkText(node: MarkdownNode): MarkdownNode[] {
  const text = node.value ?? "";
  const found = findTicketReferences(text);
  if (!found.length) return [node];
  const parts: MarkdownNode[] = [];
  let at = 0;
  for (const { start, end, number } of found) {
    if (start > at) parts.push({ type: "text", value: text.slice(at, start) });
    parts.push(ticketLink(number, [{ type: "text", value: ticketNumberLabel(number) }]));
    at = end;
  }
  if (at < text.length) parts.push({ type: "text", value: text.slice(at) });
  return parts;
}

function linkTicketReferences(node: MarkdownNode): void {
  if (!node.children || UNLINKED_NODES.has(node.type)) return;
  node.children = node.children.flatMap((child) => {
    if (child.type === "text") return linkText(child);
    if (child.type === "inlineCode") {
      const number = inlineCodeTicketNumber(child.value ?? "");
      return number === null ? [child] : [ticketLink(number, [child])];
    }
    linkTicketReferences(child);
    return [child];
  });
}

/**
 * Remark plugin: turns ticket numbers in prose, and inline code that is only a ticket
 * number, into links to that ticket's short link. It runs after GFM, so a number inside
 * a URL is already part of a link and stays as written. Nothing is looked up here: the
 * link resolves when someone clicks it.
 */
export function remarkTicketReferences() {
  return (tree: MarkdownNode) => linkTicketReferences(tree);
}

/** Whether markdown below links ticket numbers: true inside a project's tickets or chat. */
export const TicketReferencesContext = createContext(false);

export function useTicketReferencesEnabled(): boolean {
  return useContext(TicketReferencesContext);
}
