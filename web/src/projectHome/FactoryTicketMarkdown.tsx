// Ticket text as Markdown. File paths in it open in the given session's file viewer;
// callers pass a session only once the viewer can read it, else paths stay plain text.

import { useId, useMemo, useState, type ReactNode } from "react";
import { parseMarkdownIntoBlocks } from "streamdown";
import { ProseMarkdown } from "@/components/blocks/ChatMarkdown";
import { Button } from "@/components/ui/button";
import { useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { markdownPreviewText } from "@/lib/markdownPreviewText";
import { useNavigate } from "@/lib/routing";
import { getSessionSharePath } from "@/lib/shareLink";
import { cn } from "@/lib/utils";
import { FileViewerContext, type OpenFileOptions } from "@/shell/FileViewerContext";
import { citedFilePosition } from "@/shell/filePositionState";

import { ticketMediaReferences } from "./factoryTicketMediaFormat";
import { FactoryTicketMedia } from "./FactoryTicketMedia";

const NEVER_CHANGED = () => false;
/** Text longer than either bound folds to an excerpt behind "Show more". */
const FOLD_MIN_CHARACTERS = 800;
const FOLD_MIN_LINES = 12;
const PREVIEW_CHARACTERS = 600;
const PREVIEW_LINES = 8;

/** The session route that opens *path* in its file viewer, at the cited position if any. */
export function ticketFileHref(sessionId: string, path: string, options?: OpenFileOptions): string {
  const params = new URLSearchParams({ file: path });
  const position = citedFilePosition(options);
  if (position) {
    params.set("line", String(position.line));
    if (position.column) params.set("column", String(position.column));
    if (position.endLine) params.set("endLine", String(position.endLine));
  }
  return `${getSessionSharePath(encodeURIComponent(sessionId))}?${params}`;
}

/** Resolves file paths in its Markdown against *sessionId*'s workspace, as the chat does. */
function TicketFileLinks({
  sessionId,
  children,
}: {
  sessionId: string | null | undefined;
  children: ReactNode;
}) {
  const navigate = useNavigate();
  const environment = useWorkspaceEnvironment(sessionId ?? undefined);
  const value = useMemo(
    () =>
      sessionId
        ? {
            openFile: (path: string, options?: OpenFileOptions) =>
              void navigate(ticketFileHref(sessionId, path, options)),
            openGithubTab: () => void navigate(getSessionSharePath(encodeURIComponent(sessionId))),
            isChangedPath: NEVER_CHANGED,
            conversationId: sessionId,
            workspaceRoot: environment.data?.root ?? null,
            workspaceHome: environment.data?.home ?? null,
          }
        : null,
    [sessionId, navigate, environment.data],
  );
  return <FileViewerContext.Provider value={value}>{children}</FileViewerContext.Provider>;
}

/** Ticket Markdown whose file paths open in *sessionId*'s file viewer. */
export function TicketMarkdown({
  children,
  sessionId,
  projectId,
  className,
}: {
  children: string;
  sessionId?: string | null;
  projectId?: string;
  className?: string;
}) {
  const references = projectId ? ticketMediaReferences(children, projectId) : [];
  let end = 0;
  const content: ReactNode[] = [];
  for (const reference of references) {
    const before = children.slice(end, reference.start);
    if (before.trim())
      content.push(
        <ProseMarkdown key={`text-${end}`} className={cn("text-sm wrap-anywhere", className)}>
          {before}
        </ProseMarkdown>,
      );
    content.push(
      <FactoryTicketMedia
        key={`media-${reference.start}`}
        projectId={projectId!}
        fileId={reference.fileId}
        alt={reference.alt}
      />,
    );
    end = reference.end;
  }
  const rest = children.slice(end);
  if (rest.trim() || !references.length)
    content.push(
      <ProseMarkdown key={`text-${end}`} className={cn("text-sm wrap-anywhere", className)}>
        {rest}
      </ProseMarkdown>,
    );
  return (
    <TicketFileLinks sessionId={sessionId}>
      <div className="flex min-w-0 flex-col gap-2">{content}</div>
    </TicketFileLinks>
  );
}

const REFERENCE_DEFINITION = /^ {0,3}\[[^\]]+\]:/;
// A heading, a bold label or a line ending in a colon only introduces what follows it.
const LEAD_IN = /^(?:#{1,6}\s+[^\n]+|\*\*[^\n]+\*\*|__[^\n]+__|[^\n]*:)$/;

// A fence opens with three or more backticks or tildes; a backtick one's info has no backtick.
const FENCE = /^ {0,3}(`{3,}|~{3,})(.*)$/;

/**
 * Which of *lines* sit inside a fenced code block, fence lines included. A fence closes
 * on a line of only its own character, at least as long as its opener.
 */
function fencedLines(lines: readonly string[]): boolean[] {
  let opener: string | null = null;
  return lines.map((line) => {
    const fence = FENCE.exec(line);
    if (opener === null) {
      if (!fence || (fence[1].startsWith("`") && fence[2].includes("`"))) return false;
      opener = fence[1];
      return true;
    }
    const closes =
      fence !== null &&
      fence[1][0] === opener[0] &&
      fence[1].length >= opener.length &&
      !fence[2].trim();
    if (closes) opener = null;
    return true;
  });
}

/** *text* cut to *limit* characters at a word boundary, with an ellipsis when cut. */
function clipped(text: string, limit: number): string {
  if (text.length <= limit) return text;
  return `${text
    .slice(0, limit)
    .replace(/\s+\S*$/, "")
    .trimEnd()}…`;
}

/**
 * An excerpt of long Markdown: its leading whole blocks within the preview bounds, else
 * its leading lines, which Markdown renders even when a block is cut. Null when the text
 * is short enough to show whole.
 */
export function markdownExcerpt(body: string): { text: string; markdown: boolean } | null {
  if (body.length <= FOLD_MIN_CHARACTERS && body.split(/\r?\n/).length <= FOLD_MIN_LINES) {
    return null;
  }
  // Links can be defined past any cut, so text that defines them previews as plain text.
  const lines = body.split(/\r?\n/);
  const fenced = fencedLines(lines);
  const defines = (line: string, index: number) =>
    !fenced[index] && REFERENCE_DEFINITION.test(line);
  if (lines.some(defines)) {
    const shown = lines.filter((line, index) => !defines(line, index)).join("\n");
    return {
      text: clipped(markdownPreviewText(shown), PREVIEW_CHARACTERS) || "…",
      markdown: false,
    };
  }
  const kept: string[] = [];
  for (const block of parseMarkdownIntoBlocks(body)) {
    const candidate = kept.join("") + block;
    if (candidate.length > PREVIEW_CHARACTERS || candidate.split(/\r?\n/).length > PREVIEW_LINES) {
      break;
    }
    kept.push(block);
  }
  // Blank blocks and lead-ins at the end of the excerpt go with what they introduce.
  while (kept.length && (!kept.at(-1)!.trim() || LEAD_IN.test(kept.at(-1)!.trim()))) kept.pop();
  const excerpt = kept.join("").trim();
  if (excerpt) return { text: excerpt, markdown: true };
  const leading = lines.slice(0, PREVIEW_LINES).join("\n");
  if (leading.length <= PREVIEW_CHARACTERS) return { text: leading, markdown: true };
  // A cut inside a line could split bold text, a link or code, so it previews as plain text.
  return {
    text: clipped(markdownPreviewText(leading), PREVIEW_CHARACTERS) || "…",
    markdown: false,
  };
}

/** Ticket Markdown that folds a long body to an excerpt, with Show more and Show less. */
export function FoldedTicketMarkdown({
  children,
  sessionId,
  projectId,
  className,
}: {
  children: string;
  sessionId?: string | null;
  projectId?: string;
  className?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const contentId = useId();
  const excerpt = useMemo(() => markdownExcerpt(children), [children]);
  const shown = !expanded && excerpt ? excerpt : { text: children, markdown: true };
  return (
    <div className="flex flex-col items-start gap-1">
      <div id={contentId} className="w-full min-w-0">
        {shown.markdown ? (
          // Remounts on each toggle; the renderer defers a shorter text, so the whole one would linger.
          <TicketMarkdown
            key={expanded ? "whole" : "excerpt"}
            sessionId={sessionId}
            projectId={projectId}
            className={className}
          >
            {shown.text}
          </TicketMarkdown>
        ) : (
          <p className={cn("text-sm wrap-anywhere", className)}>{shown.text}</p>
        )}
      </div>
      {excerpt && (
        <Button
          type="button"
          variant="link"
          size="xs"
          className="h-auto px-0 text-muted-foreground hover:text-foreground"
          aria-controls={contentId}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? "Show less" : "Show more"}
        </Button>
      )}
    </div>
  );
}
