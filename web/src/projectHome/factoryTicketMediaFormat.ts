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
  return text.trim() ? `${text.trimEnd()}\n\n${markdown}` : markdown;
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

/** Keep uploaded references in the draft, while the text box shows the person's prose. */
export function ticketMediaEditorText(text: string, projectId: string): string {
  let end = 0;
  const prose: string[] = [];
  const references = ticketMediaReferences(text, projectId);
  if (!references.length) return text;
  for (const reference of references) {
    prose.push(text.slice(end, reference.start));
    end = reference.end;
  }
  prose.push(text.slice(end));
  return prose
    .join("")
    .replace(/\n{3,}/g, "\n\n")
    .trimEnd();
}
export function replaceTicketMediaText(current: string, prose: string, projectId: string): string {
  const links = ticketMediaReferences(current, projectId).map((reference) =>
    current.slice(reference.start, reference.end),
  );
  return links.length ? appendTicketMedia(prose, links.join("\n")) : prose;
}
