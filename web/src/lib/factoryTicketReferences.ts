import { createOpaqueHtmlTracker } from "./markdownOpaqueTags";

export const TICKET_REFERENCE = /\bT-([1-9][0-9]{0,14})\b/g;

export function factoryTicketPath(projectId: string, reference: string): string {
  return `/projects/${encodeURIComponent(projectId)}/${reference}`;
}

// A private marker keeps authored Markdown links on their usual rendering path.
const TICKET_HREF_PREFIX = `#omnigent-ticket-${Math.random().toString(36).slice(2)}-`;

export function ticketReferenceFromHref(href: string | undefined): string | null {
  if (!href?.startsWith(TICKET_HREF_PREFIX)) return null;
  const reference = href.slice(TICKET_HREF_PREFIX.length);
  return /^T-[1-9][0-9]{0,14}$/.test(reference) ? reference : null;
}

interface MarkdownNode {
  type: string;
  value?: string;
  url?: string;
  children?: MarkdownNode[];
}

export function remarkFactoryTicketReferences() {
  const visit = (node: MarkdownNode) => {
    if (
      [
        "code",
        "inlineCode",
        "link",
        "linkReference",
        "definition",
        "html",
        "math",
        "inlineMath",
      ].includes(node.type)
    )
      return;
    if (!node.children) return;
    const opaque = createOpaqueHtmlTracker();
    for (let index = 0; index < node.children.length; index += 1) {
      const child = node.children[index]!;
      if (opaque(child)) continue;
      if (child.type !== "text" || !child.value) {
        visit(child);
        continue;
      }
      const value = child.value;
      const matches = [...value.matchAll(TICKET_REFERENCE)];
      if (matches.length === 0) continue;
      // A failed URL must not restart at every dotted label or alphanumeric suffix.
      const urlPattern =
        /(^|[^a-z0-9+.-])(?:[a-z][a-z0-9+.-]*:\/\/|www\.|((?:[a-z0-9-]+\.)+[a-z0-9-]+|localhost)(?::[0-9]+)?[/?#])/gi;
      const urls: { start: number; end: number }[] = [];
      let candidate: RegExpExecArray | null;
      while ((candidate = urlPattern.exec(value)) !== null) {
        const start = candidate.index + candidate[1]!.length;
        const host = candidate[2];
        if (host && host.toLowerCase() !== "localhost") {
          const labels = host.split(".");
          if (
            !/[a-z]/i.test(labels.at(-1)!) &&
            !(labels.length === 4 && labels.every((label) => /^[0-9]+$/.test(label)))
          ) {
            // Reject before reading the body: another URL may follow this host.
            urlPattern.lastIndex = start + host.length;
            continue;
          }
        }
        let end = urlPattern.lastIndex;
        while (end < value.length && !/[\s<>]/.test(value[end]!)) end += 1;
        if (end === urlPattern.lastIndex) continue;
        urlPattern.lastIndex = end;
        urls.push({ start, end });
      }
      const replacements: MarkdownNode[] = [];
      let offset = 0;
      let urlIndex = 0;
      for (let matchIndex = 0; matchIndex < matches.length; matchIndex += 1) {
        const match = matches[matchIndex]!;
        while (urlIndex < urls.length && urls[urlIndex]!.end <= match.index) urlIndex += 1;
        const url = urls[urlIndex];
        if (url && match.index >= url.start) continue;
        if (match.index > offset)
          replacements.push({ type: "text", value: value.slice(offset, match.index) });
        replacements.push({
          type: "link",
          url: `${TICKET_HREF_PREFIX}${match[0]}`,
          children: [{ type: "text", value: match[0] }],
        });
        offset = match.index + match[0].length;
      }
      if (offset === 0) continue;
      if (offset < value.length) replacements.push({ type: "text", value: value.slice(offset) });
      node.children.splice(index, 1, ...replacements);
      index += replacements.length - 1;
    }
  };
  return visit;
}
