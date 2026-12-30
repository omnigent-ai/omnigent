import { unified } from "unified";
import remarkParse from "remark-parse";
import { classifyImage } from "@/lib/imageSource";
import { allowedVideoType } from "@/lib/videoFetch";

export const FACTORY_MEDIA_MAX_BYTES = 50 * 1024 * 1024;
/**
 * The title that marks a text link the attach flow wrote. Only these links are attachments;
 * any other link to a project file in ticket text is left alone.
 */
export const TEXT_ATTACHMENT_TITLE = "omnigent-ticket-text-attachment";
/** The server's text upload cap, MAX_TEXT_UPLOAD_BYTES in content_resolver.py. */
export const FACTORY_TEXT_MAX_BYTES = 10 * 1024 * 1024;
export const FACTORY_MEDIA_ACCEPT =
  "image/png,image/jpeg,image/gif,image/webp,image/avif,image/bmp,image/svg+xml,video/mp4,video/webm,video/quicktime,video/ogg,video/x-m4v,text/markdown,text/plain,.mp4,.webm,.mov,.ogv,.m4v,.md,.txt";
/** Whether a stored file is attached text, by the type the server recorded for it. */
export function isTicketTextType(contentType: string | null | undefined): boolean {
  return (contentType ?? "").startsWith("text/");
}

export function ticketMediaError(file: File): string | null {
  const text =
    /\.(md|txt)$/i.test(file.name) || file.type === "text/markdown" || file.type === "text/plain";
  if (
    !text &&
    classifyImage(file.type, file.name).kind === "unsupported" &&
    !allowedVideoType(file.type, file.name)
  )
    return "Choose a supported image, video or text file (PNG, JPEG, GIF, WebP, AVIF, BMP, SVG, MP4, WebM, MOV, OGV, M4V, Markdown or plain text).";
  if (!file.size) return "Empty files cannot be attached.";
  if (text && file.size > FACTORY_TEXT_MAX_BYTES) return "Each text file must be 10 MB or smaller.";
  if (file.size > FACTORY_MEDIA_MAX_BYTES) return "Each file must be 50 MB or smaller.";
  return null;
}

/**
 * Plain Markdown keeps media recoverable in the existing ticket/comment drafts. Text is a
 * link, so it isn't inlined into the comment.
 */
export function ticketMediaMarkdown(filename: string, url: string, text = false): string {
  // Escaped so emphasis or entities in a name read back as the same characters.
  const label =
    filename
      .replace(/[\\[\]\r\n]/g, " ")
      .replace(/[`*_<>~|#&]/g, "\\$&")
      .trim() || "Attachment";
  return text ? `[${label}](${url} "${TEXT_ATTACHMENT_TITLE}")` : `![${label}](${url})`;
}
export function appendTicketMedia(text: string, markdown: string): string {
  const joined = text ? `${text}\n\n${markdown}` : markdown;
  const project = /\/v1\/projects\/([0-9a-f]{32})\/files\//.exec(markdown)?.[1];
  if (!project || !text) return joined;
  const documents = ticketMediaDocuments(text, project);
  if (documents.length === 2) return text + "\n\n" + markdown;
  const expected = parsedMediaReferences(markdown, project);
  const actual = parsedMediaReferences(joined, project).filter(
    (ref) => ref.start >= text.length + 2,
  );
  return expected.length === actual.length ? joined : text + MEDIA_BOUNDARY + markdown;
}

interface MarkdownNode {
  type: string;
  url?: string;
  title?: string | null;
  value?: string;
  alt?: string | null;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: MarkdownNode[];
}
export interface TicketMediaReference {
  start: number;
  end: number;
  fileId: string;
  alt: string;
  /** An image is shown inline; a file is a link that opens the file viewer. */
  kind: "image" | "file";
}
const parser = unified().use(remarkParse);

/** Only this project's Factory file images become authenticated previews. Code stays code. */
/** The text of a node, through any emphasis or escapes the label contains. */
function linkText(node: MarkdownNode): string {
  return node.value ?? (node.children ?? []).map(linkText).join("");
}

function parsedMediaReferences(text: string, projectId: string): TicketMediaReference[] {
  const found: TicketMediaReference[] = [];
  const visit = (node: MarkdownNode) => {
    const attachedText = node.type === "link" && node.title === TEXT_ATTACHMENT_TITLE;
    if ((node.type === "image" || attachedText) && node.url) {
      const match = /^\/v1\/projects\/([0-9a-f]{32})\/files\/([0-9a-f]{32})\/content$/.exec(
        node.url,
      );
      const start = node.position?.start.offset,
        end = node.position?.end.offset;
      const label = node.type === "image" ? node.alt : linkText(node);
      if (match?.[1] === projectId && start !== undefined && end !== undefined)
        found.push({
          start,
          end,
          fileId: match[2],
          alt: label || "Attachment",
          kind: node.type === "image" ? "image" : "file",
        });
    }
    for (const child of node.children ?? []) visit(child);
  };
  visit(parser.parse(text));
  return found;
}

// A separate Markdown boundary keeps unfinished prose from consuming owned attachments.
const MEDIA_BOUNDARY = "\n\n<!-- factory:ticket-media -->\n\n";

export function ticketMediaDocuments(text: string, projectId: string): string[] {
  const boundary = text.lastIndexOf(MEDIA_BOUNDARY);
  if (boundary < 0) return [text];
  const media = text.slice(boundary + MEDIA_BOUNDARY.length);
  const refs = parsedMediaReferences(media, projectId);
  let end = 0;
  for (const ref of refs) {
    if (media.slice(end, ref.start).trim()) return [text];
    end = ref.end;
  }
  return refs.length && !media.slice(end).trim() ? [text.slice(0, boundary), media] : [text];
}

export function ticketMediaReferences(text: string, projectId: string): TicketMediaReference[] {
  const documents = ticketMediaDocuments(text, projectId);
  const first = parsedMediaReferences(documents[0], projectId);
  if (documents.length === 1) return first;
  const offset = documents[0].length + MEDIA_BOUNDARY.length;
  return first.concat(
    parsedMediaReferences(documents[1], projectId).map((ref) => ({
      ...ref,
      start: ref.start + offset,
      end: ref.end + offset,
    })),
  );
}

/** Hide only a trailing attachment group; existing inline Markdown stays in place. */
function trailingMediaStart(text: string, projectId: string): number | null {
  const references = parsedMediaReferences(text, projectId);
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
  const documents = ticketMediaDocuments(text, projectId);
  if (documents.length === 2) return documents[0];
  const start = trailingMediaStart(text, projectId);
  return start === null ? text : text.slice(0, Math.max(0, start - 2));
}
export function replaceTicketMediaText(current: string, prose: string, projectId: string): string {
  const documents = ticketMediaDocuments(current, projectId);
  const start = trailingMediaStart(current, projectId);
  const media =
    documents.length === 2 ? documents[1] : start === null ? null : current.slice(start);
  if (media === null) return prose;
  const joined = appendTicketMedia(prose, media);
  const offset = prose ? prose.length + 2 : 0;
  const expected = parsedMediaReferences(media, projectId);
  const actual = parsedMediaReferences(joined, projectId).filter((ref) => ref.start >= offset);
  return expected.length === actual.length ? joined : prose + MEDIA_BOUNDARY + media;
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
  const standalone = end === text.length || text.slice(end, end + 2) === "\n\n";
  if (standalone && start >= 2 && text.slice(start - 2, start) === "\n\n") start -= 2;
  else if (start === 0 && text.slice(end, end + 2) === "\n\n") end += 2;
  const result = text.slice(0, start) + text.slice(end);
  const documents = ticketMediaDocuments(text, projectId);
  return documents.length === 2 &&
    result.slice(documents[0].length).trim() === MEDIA_BOUNDARY.trim()
    ? documents[0]
    : result;
}
