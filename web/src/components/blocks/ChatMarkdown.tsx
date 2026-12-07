// Markdown rendering for chat text: assistant bubbles, user bubbles, and any
// other surface that shows agent-authored markdown.
//
// File and folder references the agent writes (markdown links, inline code,
// bare prose paths) open the FileViewer or Files tree: see `ChatFileReference`.
//
// Lives apart from `BlockRenderer` so approval cards can render agent markdown
// without importing the block dispatcher that renders them.

import type React from "react";
import { useInRouterContext } from "react-router-dom";
import { Link } from "@/lib/routing";
import { cloneElement, useContext, useId, useMemo, useState } from "react";
import {
  BotIcon,
  FileTextIcon,
  FolderIcon,
  GitPullRequestIcon,
  MessageSquareIcon,
} from "lucide-react";
import { defaultRemarkPlugins } from "streamdown";
import remarkBreaks from "remark-breaks";
import { normalizeExplicitMathDelimiters } from "@/components/ai-elements/mathMarkdown";
import { MessageResponse } from "@/components/ai-elements/message";
import {
  parsePullRequestRefHref,
  pullRequestRefUrl,
  remarkPullRequestRefs,
  type PullRequestRef,
} from "@/components/ai-elements/pullRequestRefs";
import {
  PROSE_FILE_REFERENCE_TAG,
  sameServerSessionPath,
  WORKSPACE_FILE_LINK_ATTR,
  WORKSPACE_IMAGE_ATTR,
} from "@/components/ai-elements/streamdown-security";
import {
  InlineCodeFileReference,
  MarkdownFileLink,
  ProseFileReference,
  STREAMDOWN_LINK_CLASS,
  useMentionedFile,
  type WithHastNode,
} from "./ChatFileReference";
import { MessageVideo, MessageVideoRowContext } from "./MessageVideo";
import { WorkspaceMarkdownImage } from "./WorkspaceMarkdownImage";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { ZoomableImage } from "@/components/ImageLightbox";
import { COMMAND_TOKEN_CLASS } from "@/components/composer/commandToken";
import { isRemoteVideoUrl } from "@/lib/video";
import { useThrottledValue } from "@/hooks/useThrottledValue";
import { withBasePath } from "@/lib/basePath";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import { cn } from "@/lib/utils";
import { parseMentionPillTitle } from "@/lib/mentionPills";
import { useFileViewerConversationId } from "@/shell/FileViewerContext";
import {
  type PullRequestInfo,
  pullRequestInfoQueryKey,
  usePullRequestInfoSnapshot,
} from "@/hooks/usePullRequests";
import { skipToken, useQuery } from "@tanstack/react-query";
import {
  sessionGithubHosts,
  sessionPullRequestTarget,
} from "@/lib/pullRequestReferences/reference";
import { type CodeHostPullRequest, parseCodeHostPullRequestUrl } from "@/lib/codeHosts";
import { isTempConvId } from "@/lib/tempConversationId";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import {
  type ChatPullRequestLinkBehavior,
  useChatPullRequestLinkBehavior,
} from "@/shell/pullRequestLinks/chatPullRequestLinkBehavior";
import {
  type PlainReferenceLook,
  PullRequestReferenceLink,
} from "@/shell/pullRequestReferences/PullRequestReferenceLink";
import { usePullRequestReferenceScope } from "@/lib/pullRequestReferences/scope";
import { usePullRequestMethodServed } from "@/pullRequestPage/pullRequestPageRoute";

/** What Streamdown marks its links with, which the chat's link styles select. */
const STREAMDOWN_LINK_DATA = { "data-streamdown": "link" };

function githubPullRequest(href: string | undefined): string | null {
  if (!href) return null;
  try {
    const url = new URL(href);
    if (url.protocol !== "https:" || url.hostname !== "github.com") return null;
    const match = url.pathname.match(/^\/[^/]+\/([^/]+)\/pull\/(\d+)\/?$/);
    return match ? `${match[1]}#${match[2]}` : null;
  } catch {
    return null;
  }
}

function PullRequestLinkLabel({ children }: { children: React.ReactNode }) {
  const words = typeof children === "string" ? children.match(/^(\S+)([\s\S]*)$/) : null;
  const prefix = (
    <>
      <GitPullRequestIcon aria-hidden="true" className="inline-block size-[1em] align-[-0.125em]" />
      {"\u00a0"}
      {words?.[1]}
    </>
  );
  return (
    <>
      {words ? <span className="whitespace-nowrap">{prefix}</span> : prefix}
      {words ? words[2] : children}
    </>
  );
}

/**
 * The in-app chat path for an `omnigent://<host>/c/<id>` link to the server this
 * page is on, or null. Links to other servers keep their deep-link href.
 */
function currentServerSessionPath(href: unknown): string | null {
  if (typeof href !== "string" || typeof window === "undefined") return null;
  return sameServerSessionPath(href, window.location);
}

/** A session link to this server, routed in the app like a session mention pill. */
function ServerSessionLink({
  path,
  className,
  children,
  target: _target,
  rel: _rel,
  ...props
}: React.ComponentPropsWithoutRef<"a"> & { path: string }) {
  const linkClass = cn(STREAMDOWN_LINK_CLASS, className);
  // Markdown also renders outside the router (stories, embeds); there the href navigates.
  return useInRouterContext() ? (
    <Link to={path} className={linkClass} data-streamdown="link" {...props}>
      {children}
    </Link>
  ) : (
    <a href={withBasePath(path)} className={linkClass} data-streamdown="link" {...props}>
      {children}
    </a>
  );
}

/**
 * Anchor renderer for markdown links. A link to a local path, its href parked
 * by `markWorkspaceFileLinks` and the path moved to `WORKSPACE_FILE_LINK_ATTR`,
 * renders as a {@link MarkdownFileLink}. Every other link (http(s), mailto,
 * in-page anchors, session and PR links) still carries its own href.
 */
function ChatLink({
  href,
  children,
  className,
  title,
  node: _node,
  ...props
}: WithHastNode<React.ComponentPropsWithoutRef<"a">>) {
  const marked = (props as Record<string, unknown>)[WORKSPACE_FILE_LINK_ATTR];
  // Scopes the desktop in-app browser route to this conversation's view.
  const conversationId = useFileViewerConversationId();

  if (typeof marked === "string" && marked) {
    const { [WORKSPACE_FILE_LINK_ATTR]: _path, ...rest } = props as Record<string, unknown>;
    return (
      <MarkdownFileLink
        path={marked}
        className={className}
        title={title}
        {...(rest as React.ComponentPropsWithoutRef<"a">)}
      >
        {children}
      </MarkdownFileLink>
    );
  }
  const pullRequestRef = parsePullRequestRefHref(href);
  if (pullRequestRef) {
    return (
      <PullRequestRefLink
        pullRequestRef={pullRequestRef}
        className={className}
        title={title}
        {...props}
      >
        {children}
      </PullRequestRefLink>
    );
  }
  const sessionPath = currentServerSessionPath(href);
  if (sessionPath) {
    return (
      <ServerSessionLink path={sessionPath} className={className} title={title} {...props}>
        {children}
      </ServerSessionLink>
    );
  }
  // Rebase an app-internal link (e.g. an agent's `/clear` "the new chat"
  // `/c/<id>`) under the deployment base path; no-op for external URLs, `#`
  // fragments, and at the origin root. The router basename does not reach raw
  // markdown anchors, so they are prefixed here.
  const rebased = typeof href === "string" ? withBasePath(href) : href;
  // Streamdown renders external links with target="_blank"; those need the
  // popup fallback so a click still works where new tabs can't open.
  const blankHref = props.target === "_blank" && typeof rebased === "string" ? rebased : null;
  const pullRequest = githubPullRequest(rebased);
  const video = typeof href === "string" && isRemoteVideoUrl(href) ? href : null;
  const linkTitle = title ?? (pullRequest || video ? rebased : undefined);
  const onClick: React.MouseEventHandler<HTMLAnchorElement> | undefined =
    blankHref === null
      ? props.onClick
      : (event) => {
          props.onClick?.(event);
          followLinkWithPopupFallback(event, blankHref, conversationId);
        };
  const label = pullRequest ? (
    <PullRequestLinkLabel>{children === href ? pullRequest : children}</PullRequestLinkLabel>
  ) : (
    children
  );
  const link = (
    <a
      href={rebased}
      className={cn(STREAMDOWN_LINK_CLASS, className)}
      title={linkTitle}
      data-streamdown="link"
      {...props}
      onClick={onClick}
    >
      {label}
    </a>
  );
  if (!video) {
    return (
      <WithChatPullRequestMenu
        href={rebased}
        reference={{
          linkProps: { ...props, onClick },
          plain: {
            className: cn(STREAMDOWN_LINK_CLASS, className),
            title: linkTitle,
            attributes: STREAMDOWN_LINK_DATA,
            children: label,
          },
          written: children === href ? undefined : children,
        }}
      >
        {link}
      </WithChatPullRequestMenu>
    );
  }
  return (
    <>
      {link}
      <MessageVideo
        src={video}
        title={typeof children === "string" ? children : "Video recording"}
      />
    </>
  );
}

/** Resolve a parked PR reference once session repo data arrives; text until then. */
function PullRequestRefLink({
  pullRequestRef,
  children,
  className,
  title,
  ...props
}: React.ComponentPropsWithoutRef<"a"> & { pullRequestRef: PullRequestRef }) {
  // Side chats resolve against their own session but open links in the parent viewer.
  const scopedConversationId = useContext(ConversationScopeContext);
  const fileViewerConversationId = useFileViewerConversationId();
  const { data } = usePullRequestInfoSnapshot(scopedConversationId ?? fileViewerConversationId);
  const url = data ? pullRequestRefUrl(pullRequestRef, data) : null;
  const prs = data?.prs;
  // A `#N` the session's own PR answered keeps that PR's provider and host, Enterprise included.
  const resolved = useMemo(
    () => (url ? sessionPullRequestTarget(url, prs ?? []) : null),
    [url, prs],
  );
  if (!url) return <span className={className}>{children}</span>;
  const onClick: React.MouseEventHandler<HTMLAnchorElement> = (event) => {
    props.onClick?.(event);
    followLinkWithPopupFallback(event, url, fileViewerConversationId);
  };
  const label = <PullRequestLinkLabel>{children}</PullRequestLinkLabel>;
  return (
    <WithChatPullRequestMenu
      href={url}
      resolved={resolved}
      reference={{
        linkProps: { ...props, onClick },
        plain: {
          className: cn(STREAMDOWN_LINK_CLASS, className),
          title: title ?? url,
          attributes: STREAMDOWN_LINK_DATA,
          children: label,
        },
        written: children,
      }}
    >
      <a
        {...props}
        href={url}
        target="_blank"
        rel="noopener noreferrer"
        className={cn(STREAMDOWN_LINK_CLASS, className)}
        title={title ?? url}
        data-streamdown="link"
        onClick={onClick}
      >
        {label}
      </a>
    </WithChatPullRequestMenu>
  );
}

/** How a chat draws a PR link as a reference: what it shows in each look, and its handlers. */
interface ChatPullRequestReferenceLook {
  linkProps: Omit<React.ComponentProps<"a">, "href" | "children">;
  /** The link as the chat draws it while the PR's status is unknown. */
  plain: PlainReferenceLook;
  /** The link's own text, where it isn't just the URL. */
  written?: React.ReactNode;
}

/**
 * With Pull Requests v2, a pull request link in a session's chat opens the chat's PR menu: link it
 * to the session, open it, or copy it. Given the link's `reference` look in a chat that reads its
 * PRs, it also shows the PR's status and a hover card with its title, state and an action. A
 * plain click opens the PR where the user chose; a side chat's links act for the side chat's own
 * session, which reaches the sidebar on screen through the opener its menu registers.
 */
function WithChatPullRequestMenu({
  href,
  resolved = null,
  reference,
  children,
}: {
  href: string | undefined;
  /** The PR as the session's own stored PR has it, for a reference resolved from one. */
  resolved?: CodeHostPullRequest | null;
  reference?: ChatPullRequestReferenceLook;
  children: React.ReactElement<React.ComponentProps<"a">>;
}) {
  const scopedConversationId = useContext(ConversationScopeContext);
  const viewerConversationId = useFileViewerConversationId();
  const pullRequestsV2 = usePullRequestsV2();
  const sessionId = scopedConversationId ?? viewerConversationId;
  const githubHosts = useSessionGithubHosts(pullRequestsV2 ? sessionId : undefined);
  const referenceScope = usePullRequestReferenceScope();
  // One identity per link while its text streams in, so a focused link's ⌘K target holds still.
  const pullRequest = useMemo(() => {
    if (!pullRequestsV2) return null;
    if (resolved) return resolved;
    return typeof href === "string" ? parseCodeHostPullRequestUrl(href, githubHosts) : null;
  }, [pullRequestsV2, resolved, href, githubHosts]);
  if (!pullRequest || !sessionId || isTempConvId(sessionId)) return children;
  if (!reference || !referenceScope?.hostSession || typeof href !== "string") {
    return (
      <ChatPullRequestPlainLink sessionId={sessionId} pullRequest={pullRequest}>
        {children}
      </ChatPullRequestPlainLink>
    );
  }
  return (
    <ChatPullRequestReferenceLink
      sessionId={sessionId}
      hostSession={referenceScope.hostSession}
      pullRequest={pullRequest}
      href={href}
      reference={reference}
    />
  );
}

/** The link's own click, after the PR opens where the user chose on a plain click. */
function openedFirst(
  behavior: ChatPullRequestLinkBehavior,
  pullRequest: CodeHostPullRequest,
  onClick: React.MouseEventHandler<HTMLAnchorElement> | undefined,
): React.MouseEventHandler<HTMLAnchorElement> {
  return (event) => {
    behavior.onClick(pullRequest, event);
    onClick?.(event);
  };
}

/**
 * Where a plain click opens a chat PR link, when that isn't the link itself: in its title beside
 * the URL, and as its accessible description, given by the hidden `description` element.
 */
function useClickDescription(
  behavior: ChatPullRequestLinkBehavior,
  pullRequest: CodeHostPullRequest,
  title: string | undefined,
): { title: string | undefined; describedBy: string | undefined; description: React.ReactNode } {
  const id = useId();
  const where = behavior.clickTitle(pullRequest);
  if (!where) return { title, describedBy: undefined, description: null };
  return {
    title: title ? `${where} · ${title}` : where,
    describedBy: id,
    description: (
      <span id={id} hidden>
        {where}
      </span>
    ),
  };
}

/** A chat PR link with no status to show: the chat's menu around it, and its click. */
function ChatPullRequestPlainLink({
  sessionId,
  pullRequest,
  children,
}: {
  sessionId: string;
  pullRequest: CodeHostPullRequest;
  children: React.ReactElement<React.ComponentProps<"a">>;
}) {
  const behavior = useChatPullRequestLinkBehavior(sessionId);
  const click = useClickDescription(behavior, pullRequest, children.props.title);
  return (
    <>
      {behavior.wrapTrigger(
        pullRequest,
        cloneElement(children, {
          onClick: openedFirst(behavior, pullRequest, children.props.onClick),
          title: click.title,
          "aria-describedby": click.describedBy,
        }),
      )}
      {click.description}
    </>
  );
}

/**
 * A chat PR link as a reference: its status and hover card where the session's host looks PRs
 * up. Where it can't, nothing is read and no card opens, so the link stays as plain as before;
 * it's the same element either way, so a menu open on it stays open as the host's answer comes.
 */
function ChatPullRequestReferenceLink({
  sessionId,
  hostSession,
  pullRequest,
  href,
  reference,
}: {
  sessionId: string;
  hostSession: string;
  pullRequest: CodeHostPullRequest;
  href: string;
  reference: ChatPullRequestReferenceLook;
}) {
  const looksUp = usePullRequestMethodServed(hostSession, "lookupPullRequest");
  const behavior = useChatPullRequestLinkBehavior(sessionId);
  const click = useClickDescription(behavior, pullRequest, reference.plain.title);
  return (
    <>
      <PullRequestReferenceLink
        reference={{ target: pullRequest, label: shortPullRequestLabel(pullRequest) }}
        href={href}
        linkProps={{
          ...reference.linkProps,
          onClick: openedFirst(behavior, pullRequest, reference.linkProps.onClick),
          // Both looks carry it, so the status arriving keeps the destination hint.
          title: click.title,
          "aria-describedby": click.describedBy,
        }}
        plain={{ ...reference.plain, title: click.title }}
        wrapTrigger={(trigger) => behavior.wrapTrigger(pullRequest, trigger)}
        cardAction={looksUp ? behavior.cardAction(pullRequest) : undefined}
      >
        {reference.written}
      </PullRequestReferenceLink>
      {click.description}
    </>
  );
}

/** `repo#123`, as the chat labels a bare PR link, for a link with no text of its own. */
function shortPullRequestLabel(pullRequest: CodeHostPullRequest): string {
  return `${pullRequest.repository.split("/").pop()}#${pullRequest.number}`;
}

/**
 * A file link's right-click menu: the shared file actions for a resolved path where a host runs
 * them, as with the tabs sidebar; otherwise it copies the path as cited.
 */
/**
 * The GitHub hosts the session's PRs are on, from its PR info already cached: an Enterprise PR's
 * link reads as GitHub's only where the session has one there. Reads nothing new.
 */
function useSessionGithubHosts(sessionId: string | undefined): readonly string[] {
  const { data } = useQuery<PullRequestInfo>({
    queryKey: pullRequestInfoQueryKey(sessionId),
    queryFn: skipToken,
  });
  const prs = data?.prs;
  const joined = useMemo(() => sessionGithubHosts(prs ?? []).join("\n"), [prs]);
  return useMemo(() => (joined ? joined.split("\n") : []), [joined]);
}

// Markdown images open in the shared lightbox on click, matching uploaded and
// generated images. (Remote `src`s are still gated by Streamdown's image
// security; this only adds the zoom affordance to whatever does render.)
function ZoomableMarkdownImage({
  src,
  alt,
  node: _node,
  [WORKSPACE_IMAGE_ATTR]: workspacePath,
  ...props
}: WithHastNode<React.ComponentProps<"img">> & { [WORKSPACE_IMAGE_ATTR]?: string }) {
  if (workspacePath) {
    return <WorkspaceMarkdownImage path={workspacePath} alt={alt ?? ""} />;
  }
  const resolvedSrc = typeof src === "string" ? src : undefined;
  return <ZoomableImage {...props} src={resolvedSrc} alt={alt ?? ""} />;
}

// Stable module-level override map so MessageResponse's shallow prop compare
// never sees a new `components` identity and re-parses needlessly.
/** Same pink as the composer's mention tokens, so a tag looks alike before and after send. */
const MENTION_PILL_CLASS =
  "inline-flex max-w-full items-center gap-1 rounded-[4px] bg-brand-accent/10 px-1 align-baseline text-[0.95em] leading-snug text-brand-accent no-underline ring-2 ring-brand-accent/10 hover:bg-brand-accent/20";

/** A tagged file in a sent message; opens it like a workspace file link. */
function FileMentionPill({
  path,
  isDir,
  lineSpan,
  children,
}: {
  path: string;
  isDir: boolean;
  lineSpan?: string;
  children: React.ReactNode;
}) {
  const open = useMentionedFile(path);
  const Icon = isDir ? FolderIcon : FileTextIcon;
  return (
    <button
      type="button"
      data-testid="mention-pill"
      className={MENTION_PILL_CLASS}
      // Disabled until the existence check says how to open the path.
      aria-disabled={open ? undefined : true}
      // The label can truncate; the hover title keeps the full path and line span.
      title={lineSpan ? `${path}:${lineSpan}` : path}
      onClick={(event) => {
        event.stopPropagation();
        open?.();
      }}
    >
      <Icon className="size-3 shrink-0" />
      <span className="truncate">{children}</span>
    </button>
  );
}

/** Links rendered as mention pills when their title carries the mention sentinel. */
function MarkdownLink(props: WithHastNode<React.ComponentPropsWithoutRef<"a">>) {
  const target = parseMentionPillTitle(props.title);
  if (!target) return <ChatLink {...props} />;
  if (target.kind === "file") {
    return (
      <FileMentionPill path={target.path} isDir={target.isDir} lineSpan={target.lineSpan}>
        {props.children}
      </FileMentionPill>
    );
  }
  return (
    <SessionMentionPill id={target.id} isSubagent={target.isSubagent}>
      {props.children}
    </SessionMentionPill>
  );
}

interface SessionMentionPillProps {
  id: string;
  isSubagent: boolean;
  children: React.ReactNode;
  /** Extra pill classes, e.g. ``"min-w-0"`` so a long title truncates in a flex row. */
  className?: string;
}

/** A session pill (e.g. ``@Fix CI``) that opens session ``id`` without reloading the page. */
export function SessionMentionPill(props: SessionMentionPillProps) {
  // Markdown also renders outside the router (stories, embeds); there the href navigates.
  return useInRouterContext() ? (
    <RoutedSessionMentionPill {...props} />
  ) : (
    <SessionPillLink {...props} />
  );
}

// The routing seam's Link rebases the href under an embed's mount, routes plain
// clicks in-app and leaves modified clicks (new tab) to the browser.
function RoutedSessionMentionPill({
  id,
  isSubagent,
  children,
  className,
}: SessionMentionPillProps) {
  return (
    <Link
      to={`/c/${encodeURIComponent(id)}`}
      data-testid="mention-pill"
      className={cn(MENTION_PILL_CLASS, className)}
      title={isSubagent ? "Subagent" : "Session"}
      onClick={(event) => event.stopPropagation()}
    >
      <SessionPillContent isSubagent={isSubagent}>{children}</SessionPillContent>
    </Link>
  );
}

function SessionPillLink({ id, isSubagent, children, className }: SessionMentionPillProps) {
  return (
    <a
      data-testid="mention-pill"
      href={withBasePath(`/c/${encodeURIComponent(id)}`)}
      className={cn(MENTION_PILL_CLASS, className)}
      title={isSubagent ? "Subagent" : "Session"}
      onClick={(event) => event.stopPropagation()}
    >
      <SessionPillContent isSubagent={isSubagent}>{children}</SessionPillContent>
    </a>
  );
}

function SessionPillContent({
  isSubagent,
  children,
}: {
  isSubagent: boolean;
  children: React.ReactNode;
}) {
  const Icon = isSubagent ? BotIcon : MessageSquareIcon;
  return (
    <>
      <Icon className="size-3 shrink-0" />
      <span className="truncate">{children}</span>
    </>
  );
}

const FILE_PATH_AWARE_COMPONENTS = {
  inlineCode: InlineCodeFileReference,
  [PROSE_FILE_REFERENCE_TAG]: ProseFileReference,
  img: ZoomableMarkdownImage,
  a: MarkdownLink,
};

function LeadingCommandToken({ children }: WithHastNode<React.ComponentPropsWithoutRef<"kbd">>) {
  return <span className={COMMAND_TOKEN_CLASS}>{children}</span>;
}

const LEADING_COMMAND_COMPONENTS = { ...FILE_PATH_AWARE_COMPONENTS, kbd: LeadingCommandToken };

// How often the live (growing) assistant bubble re-parses its markdown. The
// store pump commits a new, longer text up to once per animation frame (~60/s);
// without this the whole accumulated message is re-parsed on every commit. ~10/s
// is smooth to read and cuts the per-frame parse cost. Trailing-edge, so the
// final text still appears within this window of the last token.
const STREAM_MARKDOWN_THROTTLE_MS = 100;

// Defense-in-depth against a pathological text block locking the tab.
// A user message whose text is a ~50KB unbroken base64 data URL
// — e.g. an image block accidentally serialized into the text stream — both
// jams the full markdown pipeline (Shiki/KaTeX/mermaid + rehype) on the main
// thread AND forces the browser to lay out one ~50K-char line with no break
// opportunities. Either heuristic below routes such a block to plain,
// break-anywhere rendering that bypasses markdown entirely.
//
// `MAX_MARKDOWN_TEXT_LENGTH`: total size above which we never run markdown.
// `MAX_UNBROKEN_TOKEN_LENGTH`: longest run of non-whitespace chars above which
//   layout becomes pathological regardless of total size (base64, long URLs).
// `MAX_PLAINTEXT_DISPLAY_LENGTH`: hard cap on what we paint even as plain text,
//   so a multi-MB payload can't blow up the DOM; the rest is elided.
const MAX_MARKDOWN_TEXT_LENGTH = 50_000;
const MAX_UNBROKEN_TOKEN_LENGTH = 5_000;
const MAX_PLAINTEXT_DISPLAY_LENGTH = 200_000;

/**
 * Longest run of consecutive non-whitespace characters in `text`. ASCII
 * whitespace (space, tab, CR, LF, FF, VT) resets the run — those are the
 * break opportunities the layout engine can use. O(n), single pass.
 */
function longestUnbrokenRun(text: string): number {
  let max = 0;
  let current = 0;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    // 32 = space; 9..13 = tab, LF, VT, FF, CR.
    if (code === 32 || (code >= 9 && code <= 13)) {
      current = 0;
    } else {
      current += 1;
      if (current > max) max = current;
    }
  }
  return max;
}

/**
 * Whether `text` should bypass the markdown pipeline because rendering it
 * there would risk locking the tab. See the constants above for the why.
 */
function isPathologicalText(text: string): boolean {
  return (
    text.length > MAX_MARKDOWN_TEXT_LENGTH || longestUnbrokenRun(text) > MAX_UNBROKEN_TOKEN_LENGTH
  );
}

/**
 * Plain, break-anywhere fallback for a pathological text block — no markdown.
 * `whitespace-pre-wrap` keeps newlines; `break-all` gives the layout engine a
 * break opportunity inside an otherwise unbreakable token. Over-long payloads
 * are elided so the DOM node itself can't grow without bound.
 */
function PlainTextFallback({ text, className }: { text: string; className?: string }) {
  const truncated = text.length > MAX_PLAINTEXT_DISPLAY_LENGTH;
  const shown = truncated ? text.slice(0, MAX_PLAINTEXT_DISPLAY_LENGTH) : text;
  return (
    <div
      className={cn(
        "plain-text-fallback whitespace-pre-wrap break-all font-mono text-sm",
        className,
      )}
    >
      {shown}
      {truncated && (
        <span className="text-muted-foreground">
          {`\n… [${text.length - MAX_PLAINTEXT_DISPLAY_LENGTH} more characters not shown]`}
        </span>
      )}
    </div>
  );
}

interface MarkdownNode {
  type: string;
  children?: MarkdownNode[];
}

interface MarkdownTextNode extends MarkdownNode {
  value?: string;
  data?: { hName?: string };
}

/** Tag the leading token in mdast, as sanitize strips classes from raw HTML. */
function remarkLeadingCommand(token: string) {
  return (tree: MarkdownTextNode) => {
    const paragraph = tree.children?.[0];
    if (paragraph?.type !== "paragraph" || !paragraph.children) return;
    const first: MarkdownTextNode | undefined = paragraph.children[0];
    if (first?.type !== "text" || !first.value?.startsWith(token)) return;
    const rest = first.value.slice(token.length);
    if (rest !== "" && !/^\s/.test(rest)) return;
    const marked: MarkdownTextNode[] = [{ type: "text", value: token, data: { hName: "kbd" } }];
    if (rest) marked.push({ type: "text", value: rest });
    paragraph.children.splice(0, 1, ...marked);
  };
}

/** Turns raw HTML nodes into text nodes holding the same source. */
function remarkHtmlAsText() {
  const visit = (node: MarkdownNode) => {
    if (node.type === "html") node.type = "text";
    node.children?.forEach(visit);
  };
  return visit;
}

/**
 * Wraps `MessageResponse` with {@link InlineCodeFileReference} via Streamdown's
 * `inlineCode` slot — NOT `code` — so fenced code blocks keep their default
 * `<pre>` wrapper and Shiki highlighting. Overriding `code` here would replace
 * block rendering too, stripping `<pre>` and collapsing whitespace.
 *
 * When `breaks` is set, single newlines render as `<br>` (remark-breaks)
 * instead of collapsing to spaces per CommonMark. Used for user bubbles,
 * where people type multi-line messages without blank-line paragraph
 * separators and expect their line breaks preserved. NOTE: Streamdown's
 * `remarkPlugins` prop *replaces* its defaults rather than merging, so we
 * extend `defaultRemarkPlugins` (which carries remark-gfm) — passing
 * `[remarkBreaks]` alone would silently drop GFM tables / strikethrough.
 *
 * When `literalHtml` is set, raw HTML shows as written instead of rendering,
 * so markup or comments in a tool's text can't hide part of it.
 *
 * When `linkPullRequestRefs` is set, `#1234`, `PR 1234` and `owner/repo#12` link to the
 * PR in the session's repo. Opt-in because tool output often contains non-PR `#N`.
 *
 * `leadingCommand` tints that token where it opens the text, without changing
 * how the rest parses. Only for text whose raw HTML renders as text.
 */
export function FilePathAwareMessageResponse({
  children,
  breaks = false,
  literalHtml = false,
  leadingCommand,
  isStreaming = false,
  linkPullRequestRefs = false,
  components: componentOverrides,
  ...props
}: React.ComponentProps<typeof MessageResponse> & {
  breaks?: boolean;
  literalHtml?: boolean;
  linkPullRequestRefs?: boolean;
  leadingCommand?: string;
}) {
  const components = useMemo(() => {
    const defaults =
      leadingCommand === undefined ? FILE_PATH_AWARE_COMPONENTS : LEADING_COMMAND_COMPONENTS;
    return componentOverrides ? { ...defaults, ...componentOverrides } : defaults;
  }, [leadingCommand, componentOverrides]);
  const [videoRow, setVideoRow] = useState<HTMLElement | null>(null);

  // Extend (don't replace) Streamdown's defaults so remark-gfm survives. With
  // no option set we pass `undefined` so Streamdown uses its defaults unchanged.
  const remarkPlugins = useMemo(
    () =>
      breaks || literalHtml || linkPullRequestRefs || leadingCommand !== undefined
        ? [
            ...Object.values(defaultRemarkPlugins),
            // Before the leading command split: PR splitting rebuilds text nodes, which
            // would drop its `kbd` tag, and its new nodes have no source position.
            ...(linkPullRequestRefs ? [remarkPullRequestRefs] : []),
            ...(literalHtml ? [remarkHtmlAsText] : []),
            ...(leadingCommand !== undefined
              ? [[remarkLeadingCommand, leadingCommand] as [typeof remarkLeadingCommand, string]]
              : []),
            ...(breaks ? [remarkBreaks] : []),
          ]
        : undefined,
    [breaks, literalHtml, linkPullRequestRefs, leadingCommand],
  );

  // Throttle the markdown so the live (still-growing) bubble re-parses a few
  // times per second instead of on every store commit. `children` is a string
  // at both call sites (a text RenderItem and the user bubble); finalized/static
  // text changes once, which emits immediately, so this is a no-op off the
  // streaming path. The hook must be called unconditionally (rules of hooks), so
  // non-string children (none today) pass an inert "" and bypass the result.
  const isString = typeof children === "string";
  const normalizedText = useMemo(
    () => (isString ? normalizeExplicitMathDelimiters(children as string) : ""),
    [isString, children],
  );
  const throttledText = useThrottledValue(normalizedText, STREAM_MARKDOWN_THROTTLE_MS);

  // Defense-in-depth: a string child that is huge or carries a
  // giant unbroken token (e.g. a base64 data URL serialized into the text
  // stream) would lock the tab in the markdown pipeline + layout. Render it as
  // plain break-anywhere text instead. Both call sites (assistant text blocks
  // and the user bubble) flow through here, so this one guard covers both.
  const pathological = useMemo(
    () => isString && isPathologicalText(children as string),
    [isString, children],
  );
  if (pathological) {
    return <PlainTextFallback text={children as string} className={props.className} />;
  }

  return (
    <MessageVideoRowContext.Provider value={videoRow}>
      <MessageResponse
        // Streamdown's memo ignores plugin changes, so a command published after
        // the first render needs a fresh tree.
        key={leadingCommand}
        {...props}
        components={components}
        remarkPlugins={remarkPlugins}
        markFileLinks
        // The shown text can trail the latest by one interval after the stream ends.
        isStreaming={isStreaming || throttledText !== normalizedText}
      >
        {isString ? throttledText : children}
      </MessageResponse>
      {/* Several videos scroll sideways instead of stacking. */}
      <div
        ref={setVideoRow}
        data-testid="message-videos"
        className="flex gap-2 overflow-x-auto empty:hidden"
      />
    </MessageVideoRowContext.Provider>
  );
}

// Keeps headings at the surrounding text's size; `!` beats the unlayered rules in index.css.
const PROSE_MARKDOWN_CLASS =
  "[&_:is(h1,h2,h3,h4,h5,h6)]:mt-3! [&_:is(h1,h2,h3,h4,h5,h6)]:mb-1! [&_[data-streamdown^=heading]]:text-sm!";

/**
 * Finished Markdown written for people outside a chat bubble, such as a tool's
 * prose or a workflow step's description. Its headings keep the surrounding
 * size, its line breaks stay, and raw HTML, such as a `<date>` placeholder,
 * shows as written.
 */
export function ProseMarkdown({
  children,
  className,
  components,
  allowWorkspaceImages,
}: {
  children: string;
  className?: string;
  components?: React.ComponentProps<typeof MessageResponse>["components"];
  allowWorkspaceImages?: boolean;
}) {
  return (
    <FilePathAwareMessageResponse
      mode="static"
      breaks
      literalHtml
      components={components}
      allowWorkspaceImages={allowWorkspaceImages}
      className={cn(PROSE_MARKDOWN_CLASS, className)}
    >
      {children}
    </FilePathAwareMessageResponse>
  );
}
