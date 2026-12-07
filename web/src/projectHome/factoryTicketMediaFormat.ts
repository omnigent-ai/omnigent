import { unified } from "unified";
import remarkParse from "remark-parse";
import { classifyImage } from "@/lib/imageSource";
import { allowedVideoType } from "@/lib/videoFetch";

export const FACTORY_MEDIA_MAX_BYTES = 50 * 1024 * 1024;
export const FACTORY_MEDIA_ACCEPT =
  "image/png,image/jpeg,image/gif,image/webp,image/avif,image/bmp,image/svg+xml,video/mp4,video/webm,video/quicktime,video/ogg,video/x-m4v,.mp4,.webm,.mov,.ogv,.m4v";

export function ticketMediaError(file: File): string | null {
  if (
    classifyImage(file.type, file.name).kind === "unsupported" &&
    !allowedVideoType(file.type, file.name)
  )
    return "Choose a supported image or video (PNG, JPEG, GIF, WebP, AVIF, BMP, SVG, MP4, WebM, MOV, OGV or M4V).";
  if (!file.size) return "Empty files cannot be attached.";
  if (file.size > FACTORY_MEDIA_MAX_BYTES) return "Each image or video must be 50 MB or smaller.";
  return null;
}

/** Plain Markdown keeps media recoverable in the existing ticket/comment drafts. */
export function ticketMediaMarkdown(filename: string, url: string): string {
  const alt = filename.replace(/[\\[\]\r\n]/g, " ").trim() || "Attachment";
  return `![${alt}](${url})`;
}
export function appendTicketMedia(text: string, markdown: string): string {
  return text ? `${text}\n\n${markdown}` : markdown;
}

interface MarkdownNode {
  type: string;
  url?: string;
  alt?: string | null;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: MarkdownNode[];
}
export interface TicketMediaReference {
  start: number;
  end: number;
  fileId: string;
  alt: string;
}
const parser = unified().use(remarkParse);

/** Only this project's Factory file images become authenticated previews. Code stays code. */
export function ticketMediaReferences(text: string, projectId: string): TicketMediaReference[] {
  const found: TicketMediaReference[] = [];
  const visit = (node: MarkdownNode) => {
    if (node.type === "image" && node.url) {
      const match = /^\/v1\/projects\/([0-9a-f]{32})\/files\/([0-9a-f]{32})\/content$/.exec(
        node.url,
      );
      const start = node.position?.start.offset,
        end = node.position?.end.offset;
      if (match?.[1] === projectId && start !== undefined && end !== undefined)
        found.push({ start, end, fileId: match[2], alt: node.alt || "Attachment" });
    }
    for (const child of node.children ?? []) visit(child);
  };
  visit(parser.parse(text));
  return found;
}

/** Hide only a trailing attachment group; existing inline Markdown stays in place. */
function trailingMediaStart(text: string, projectId: string): number | null {
  const references = ticketMediaReferences(text, projectId);
  let index = references.length - 1;
  if (index < 0 || references[index].end !== text.length) return null;
  while (index > 0) {
    const gap = text.slice(references[index - 1].end, references[index].start);
    if (gap !== "\n" && gap !== "\n\n") break;
    index -= 1;
  }
  const start = references[index].start;
  return start === 0 || text.slice(start - 2, start) === "\n\n" ? start : null;
}

/** Remove exactly the attachment separator, preserving every character of typed prose. */
export function ticketMediaEditorText(text: string, projectId: string): string {
  const start = trailingMediaStart(text, projectId);
  return start === null ? text : text.slice(0, Math.max(0, start - 2));
}
export function replaceTicketMediaText(current: string, prose: string, projectId: string): string {
  const start = trailingMediaStart(current, projectId);
  return start === null ? prose : appendTicketMedia(prose, current.slice(start));
}

export function removeTicketMedia(
  text: string,
  projectId: string,
  fileId: string,
  occurrence: number,
): string {
  const reference = ticketMediaReferences(text, projectId).filter((item) => item.fileId === fileId)[
    occurrence
  ];
  if (!reference) return text;
  let { start, end } = reference;
  if (start >= 2 && text.slice(start - 2, start) === "\n\n") start -= 2;
  else if (start === 0 && text.slice(end, end + 2) === "\n\n") end += 2;
  return text.slice(0, start) + text.slice(end);
}
