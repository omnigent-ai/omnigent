// Ticket text as Markdown. File paths in it open in the given session's file viewer;
// callers pass a session only once the viewer can read it, else paths stay plain text.

import {
  createContext,
  useContext,
  useId,
  useMemo,
  useState,
  type ReactNode,
  type ComponentProps,
} from "react";
import {
  parsePullRequestRefHref,
  remarkPullRequestRefs,
  type PullRequestRef,
  type PullRequestRefOptions,
} from "@/components/ai-elements/pullRequestRefs";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { ticketPullRequestParts } from "./TicketPullRequestLink";
import { parseMarkdownIntoBlocks } from "streamdown";
import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";
import type { Element, ElementContent } from "hast";
import {
  MarkdownLink,
  ProseMarkdown,
  ticketMentionMatcher,
} from "@/components/blocks/ChatMarkdown";
import {
  WORKSPACE_FILE_LINK_ATTR,
  WORKSPACE_IMAGE_ATTR,
} from "@/components/ai-elements/streamdown-security";
import { Button } from "@/components/ui/button";
import { useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { markdownPreviewText } from "@/lib/markdownPreviewText";
import { useNavigate } from "@/lib/routing";
import { getSessionSharePath } from "@/lib/shareLink";
import { cn } from "@/lib/utils";
import { FileViewerContext, type OpenFileOptions } from "@/shell/FileViewerContext";
import { citedFilePosition } from "@/shell/filePositionState";
import type { PersonMentionForm, RoleMentionForm } from "@/lib/mentionPills";

import type { LoadedTicketPullRequests } from "./FactoryTicketPullRequests";
import { FactoryTicketFileLink } from "./FactoryTicketFileLink";
import { ActivityMediaOpensViewer, FactoryTicketMedia } from "./FactoryTicketMedia";
import { TEXT_ATTACHMENT_TITLE, ticketMediaDocuments } from "./factoryTicketMediaFormat";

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

function useTicketPullRequestReferences(linkedPullRequests?: LoadedTicketPullRequests) {
  return useMemo(() => {
    if (!linkedPullRequests) return undefined;
    const byReference = new Map<string, string | null>();
    if (!linkedPullRequests.complete) return byReference;
    for (const url of linkedPullRequests.urls) {
      const parsed = parseHttpUrl(url);
      const parts = parsed && ticketPullRequestParts(parsed);
      if (!parts) continue;
      const keys = [parts.number];
      if (parts.repository) {
        keys.push(`${parts.repository.toLowerCase()}#${parts.number}`);
        keys.push(`pr-${parts.number}`);
      }
      for (const key of keys) {
        const previous = byReference.get(key);
        byReference.set(key, previous === undefined || previous === url ? url : null);
      }
    }
    return byReference;
  }, [linkedPullRequests]);
}

function ticketPullRequestReferenceUrl(
  reference: PullRequestRef,
  pullRequests: ReadonlyMap<string, string | null> | undefined,
) {
  const key = reference.repo
    ? `${reference.repo.toLowerCase()}#${reference.number}`
    : reference.afterWord
      ? `pr-${reference.number}`
      : reference.number;
  return pullRequests?.get(key);
}

const TicketPullRequestsContext = createContext<ReadonlyMap<string, string | null> | undefined>(
  undefined,
);
const TicketMediaProjectContext = createContext<string | undefined>(undefined);
function TicketMarkdownImage({
  alt,
  [WORKSPACE_IMAGE_ATTR]: path,
}: ComponentProps<"img"> & { [WORKSPACE_IMAGE_ATTR]?: string }) {
  const projectId = useContext(TicketMediaProjectContext);
  const match = /^\/v1\/projects\/([0-9a-f]{32})\/files\/([0-9a-f]{32})\/content$/.exec(path ?? "");
  return projectId && match?.[1] === projectId ? (
    <FactoryTicketMedia projectId={projectId} fileId={match[2]} alt={alt || "Attachment"} />
  ) : (
    <span>{alt || "Attachment unavailable"}</span>
  );
}
function TicketMarkdownLink({
  openProjectFiles = false,
  ...props
}: ComponentProps<"a"> & { openProjectFiles?: boolean }) {
  const projectId = useContext(TicketMediaProjectContext);
  const pullRequests = useContext(TicketPullRequestsContext);
  const reference = pullRequests && parsePullRequestRefHref(props.href);
  if (reference) {
    const url = ticketPullRequestReferenceUrl(reference, pullRequests);
    return url ? (
      <MarkdownLink
        {...props}
        href={url}
        target="_blank"
        rel="noopener noreferrer"
        onClick={(event) => event.stopPropagation()}
      />
    ) : (
      <span>{props.children}</span>
    );
  }
  // File-path links park their href and keep the path on the marked attribute.
  const marked = (props as Record<string, unknown>)[WORKSPACE_FILE_LINK_ATTR];
  const fileHref = typeof marked === "string" ? marked : props.href;
  const match = /^\/v1\/projects\/([0-9a-f]{32})\/files\/([0-9a-f]{32})\/content$/.exec(
    fileHref ?? "",
  );
  return projectId &&
    match?.[1] === projectId &&
    (props.title === TEXT_ATTACHMENT_TITLE || openProjectFiles) ? (
    <FactoryTicketFileLink
      projectId={projectId}
      fileId={match[2]}
      renderTrigger={
        props.title === TEXT_ATTACHMENT_TITLE
          ? undefined
          : (open) => (
              <MarkdownLink
                {...props}
                onClick={(event) => {
                  if (pullRequests) event.stopPropagation();
                  if (
                    event.button !== 0 ||
                    event.ctrlKey ||
                    event.metaKey ||
                    event.shiftKey ||
                    event.altKey
                  )
                    return;
                  event.preventDefault();
                  open();
                }}
              />
            )
      }
    >
      {props.children}
    </FactoryTicketFileLink>
  ) : (
    <MarkdownLink
      {...props}
      onClick={pullRequests ? (event) => event.stopPropagation() : props.onClick}
    />
  );
}
function containsMarkdownMedia(node: ElementContent): boolean {
  return (
    node.type === "element" &&
    (node.tagName === "img" ||
      node.tagName === "video" ||
      node.children.some(containsMarkdownMedia))
  );
}
// Linked previews keep their author's link; other same-project file links in activity open the viewer.
function TicketMediaLink(props: ComponentProps<"a"> & { node?: Element }) {
  const opensViewer = useContext(ActivityMediaOpensViewer);
  return (
    <ActivityMediaOpensViewer.Provider value={false}>
      <TicketMarkdownLink
        {...props}
        openProjectFiles={opensViewer && !props.node?.children.some(containsMarkdownMedia)}
      />
    </ActivityMediaOpensViewer.Provider>
  );
}
const TICKET_MEDIA_COMPONENTS = { img: TicketMarkdownImage, a: TicketMediaLink };
// Without a project, only links change, so ordinary images render as before.
const TICKET_LINK_COMPONENTS = { a: TicketMarkdownLink };

/** Ticket Markdown whose file paths open in *sessionId*'s file viewer. */
export function TicketMarkdown({
  children,
  sessionId,
  projectId,
  className,
  allowLongTokens,
  personMentions,
  roleMentions,
  linkComponent,
  linkedPullRequests,
  incompleteAt,
  maxMarkdownLength,
}: {
  children: string;
  sessionId?: string | null;
  projectId?: string;
  className?: string;
  allowLongTokens?: boolean;
  personMentions?: readonly PersonMentionForm[];
  roleMentions?: readonly RoleMentionForm[];
  linkComponent?: NonNullable<ComponentProps<typeof ProseMarkdown>["components"]>["a"];
  linkedPullRequests?: LoadedTicketPullRequests;
  incompleteAt?: number;
  maxMarkdownLength?: number;
}) {
  const pullRequests = useTicketPullRequestReferences(linkedPullRequests);
  return (
    <TicketPullRequestsContext.Provider value={pullRequests}>
      <TicketMediaProjectContext.Provider value={projectId}>
        <TicketFileLinks sessionId={sessionId}>
          {(projectId ? ticketMediaDocuments(children, projectId) : [children]).map(
            (document, index) => (
              <ProseMarkdown
                key={`${index === 0 ? "prose" : "attachments"}:${incompleteAt ?? "complete"}`}
                className={cn("text-sm wrap-anywhere", className)}
                components={
                  projectId
                    ? TICKET_MEDIA_COMPONENTS
                    : linkComponent
                      ? { a: linkComponent }
                      : linkedPullRequests
                        ? TICKET_LINK_COMPONENTS
                        : undefined
                }
                // References resolve only through the ticket link component; a caller's own
                // link component gets them as plain text.
                linkPullRequestRefs={
                  linkedPullRequests !== undefined && (Boolean(projectId) || !linkComponent)
                    ? { allowRepositoryPaths: true, incompleteAt }
                    : false
                }
                allowWorkspaceImages={Boolean(projectId)}
                allowLongTokens={allowLongTokens}
                personMentions={personMentions}
                roleMentions={roleMentions}
                maxMarkdownLength={maxMarkdownLength}
              >
                {document}
              </ProseMarkdown>
            ),
          )}
        </TicketFileLinks>
      </TicketMediaProjectContext.Provider>
    </TicketPullRequestsContext.Provider>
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

const previewParser = unified().use(remarkParse).use(remarkGfm);
interface PreviewNode {
  type: string;
  value?: string;
  alt?: string | null;
  url?: string;
  identifier?: string;
  children?: PreviewNode[];
}
interface PreviewSegment {
  text: string;
  url?: string;
}

/** Flatten only after the shared PR parser has excluded code, escapes and authored links. */
function linkedMarkdownPreview(body: string, options: PullRequestRefOptions): PreviewSegment[] {
  const tree = previewParser.parse(body);
  remarkPullRequestRefs(options)(tree, { value: body });
  const definitions = new Map<string, string>();
  const collectDefinitions = (node: PreviewNode) => {
    if (
      node.type === "definition" &&
      node.identifier &&
      node.url &&
      !definitions.has(node.identifier)
    ) {
      definitions.set(node.identifier, node.url);
    }
    node.children?.forEach(collectDefinitions);
  };
  collectDefinitions(tree);
  const flatten = (node: PreviewNode, url?: string): PreviewSegment[] => {
    if (node.type === "definition") return [];
    const href =
      node.type === "link"
        ? node.url
        : node.type === "linkReference"
          ? definitions.get(node.identifier ?? "")
          : url;
    if (node.type === "break") return [{ text: " " }];
    if (node.value !== undefined || node.alt != null) {
      return [{ text: (node.value ?? node.alt ?? "").replace(/\s+/g, " "), url: href }];
    }
    const blocks = ["root", "blockquote", "list", "listItem", "table", "tableRow"].includes(
      node.type,
    );
    return (node.children ?? []).reduce<PreviewSegment[]>((segments, child) => {
      const next = flatten(child, href);
      if (blocks && segments.length && next.length) {
        const last = segments.at(-1)!.text;
        segments.push({ text: /[.!?:;,]["')\]]*$/.test(last) ? " " : " · " });
      }
      segments.push(...next);
      return segments;
    }, []);
  };
  const segments = flatten(tree);
  const text = segments.map((segment) => segment.text).join("");
  const preview = clipped(text, PREVIEW_CHARACTERS);
  const kept = preview.endsWith("…") && preview !== text ? preview.length - 1 : preview.length;
  let offset = 0;
  const shown = segments.flatMap<PreviewSegment>((segment) => {
    const length = Math.min(segment.text.length, Math.max(0, kept - offset));
    offset += segment.text.length;
    const url =
      length < segment.text.length && parsePullRequestRefHref(segment.url)
        ? undefined
        : segment.url;
    return length ? [{ text: segment.text.slice(0, length), url }] : [];
  });
  if (kept < text.length) shown.push({ text: "…" });
  return shown.length ? shown : [{ text: "…" }];
}

/** Ticket Markdown that folds a long body to an excerpt, with Show more and Show less. */
export function FoldedTicketMarkdown({
  children,
  sessionId,
  projectId,
  className,
  personMentions,
  roleMentions,
  linkedPullRequests,
}: {
  children: string;
  sessionId?: string | null;
  projectId?: string;
  className?: string;
  personMentions?: readonly PersonMentionForm[];
  roleMentions?: readonly RoleMentionForm[];
  linkedPullRequests?: LoadedTicketPullRequests;
}) {
  const [expanded, setExpanded] = useState(false);
  const contentId = useId();
  const pullRequests = useTicketPullRequestReferences(linkedPullRequests);
  const excerpt = useMemo(() => markdownExcerpt(children), [children]);
  const preview = useMemo(
    () =>
      excerpt && !excerpt.markdown && pullRequests?.size
        ? linkedMarkdownPreview(children, {
            allowRepositoryPaths: true,
            protectedRanges: ticketMentionMatcher([
              ...(roleMentions ?? []),
              ...(personMentions ?? []).map(({ form, label }) => ({ form, label })),
            ]),
          })
        : null,
    [children, excerpt, pullRequests, roleMentions, personMentions],
  );
  const shown = !expanded && excerpt ? excerpt : { text: children, markdown: true };
  let previewOffset = 0;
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
            personMentions={personMentions}
            roleMentions={roleMentions}
            linkedPullRequests={linkedPullRequests}
          >
            {shown.text}
          </TicketMarkdown>
        ) : (
          <TicketPullRequestsContext.Provider value={pullRequests}>
            <p className={cn("text-sm wrap-anywhere", className)}>
              {preview
                ? preview.map(({ text, url }) => {
                    previewOffset += text.length;
                    // Authored links stay plain text until the full Markdown renderer is shown.
                    const href = parsePullRequestRefHref(url) ? url : undefined;
                    return href ? (
                      <TicketMarkdownLink key={previewOffset} href={href}>
                        {text}
                      </TicketMarkdownLink>
                    ) : (
                      text
                    );
                  })
                : shown.text}
            </p>
          </TicketPullRequestsContext.Provider>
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
