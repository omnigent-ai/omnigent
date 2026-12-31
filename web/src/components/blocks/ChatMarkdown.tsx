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
import { Link, useNavigate, useRebasePath } from "@/lib/routing";
import { cloneElement, useContext, useMemo, useState } from "react";
import {
  BotIcon,
  FileTextIcon,
  FolderIcon,
  GitPullRequestIcon,
  MessageSquareIcon,
  PinIcon,
  PinOffIcon,
} from "lucide-react";
import { toast } from "sonner";
import { defaultRemarkPlugins } from "streamdown";
import remarkBreaks from "remark-breaks";
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { normalizeExplicitMathDelimiters } from "@/components/ai-elements/mathMarkdown";
import { MessageResponse, useIsStreamingText } from "@/components/ai-elements/message";
import {
  parsePullRequestRefHref,
  pullRequestRefUrl,
  remarkPullRequestRefs,
  type PullRequestRefOptions,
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
  InsideMarkdownLinkContext,
  MarkdownFileLink,
  STREAMDOWN_LINK_CLASS,
  ProseFileReference,
  useMentionedFile,
  type WithHastNode,
} from "./ChatFileReference";
import { MessageVideo, MessageVideoRowContext } from "./MessageVideo";
import { WorkspaceMarkdownImage } from "./WorkspaceMarkdownImage";
import { FactoryTicketLink, useFactoryTicketLinks } from "./FactoryTicketLink";
import {
  remarkFactoryTicketReferences,
  ticketReferenceFromHref,
} from "@/lib/factoryTicketReferences";
import { ProjectFileScopeContext } from "@/projectHome/projectFileViewerScope";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { useDisplayedTranscriptId } from "@/components/chat/displayedTranscript";
import { ZoomableImage } from "@/components/ImageLightbox";
import { COMMAND_TOKEN_CLASS } from "@/components/composer/commandToken";
import { isRemoteVideoUrl } from "@/lib/video";
import { useThrottledValue } from "@/hooks/useThrottledValue";
import { withBasePath } from "@/lib/basePath";
import {
  projectFileLinkWithoutSliceKey,
  projectFileContentViewerUrl,
  projectViewerLinkWithoutSliceKey,
  withProjectSliceKey,
} from "@/lib/projectUrl";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import { inlineCodeUrlHref } from "@/lib/inlineCodeUrl";
import { createOpaqueHtmlTracker } from "@/lib/markdownOpaqueTags";
import { IN_APP_SPACE_OPEN, sameServerSpacePath } from "@/spaces/ui/spaceNavigation";
import { isPlainSpaceClick } from "@/spaces/ui/useOpenSpaceInPlace";
import {
  isPinned,
  normalizePinnableUrl,
  pinResultMessage,
  pinSessionLink,
  shortUrlLabel,
  unpinSessionLink,
  usePinnedSessionLinks,
} from "@/lib/pinnedSessionLinks";
import { cn } from "@/lib/utils";
import {
  parseMentionPillTitle,
  type PersonMentionForm,
  type RoleMentionForm,
} from "@/lib/mentionPills";
import { randomUUID } from "@/lib/randomUUID";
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
import {
  type CodeHostPullRequest,
  parseCodeHostPullRequestUrl,
  pullRequestLinkParts,
} from "@/lib/codeHosts";
import { isTempConvId } from "@/lib/tempConversationId";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { useChatPullRequestLinkBehavior } from "@/shell/pullRequestLinks/chatPullRequestLinkBehavior";
import {
  type PlainReferenceLook,
  PullRequestReferenceLink,
  type PullRequestReferenceLinkBehavior,
  usePullRequestClickDescription,
} from "@/shell/pullRequestReferences/PullRequestReferenceLink";
import { usePullRequestReferenceScope } from "@/lib/pullRequestReferences/scope";
import { usePullRequestMethodServed } from "@/pullRequestPage/pullRequestPageRoute";
import { FactoryAvatar } from "@/projectHome/FactoryAvatar";
import { usePullRequestMetadataSession } from "@/lib/pullRequestMetadata/react";
import { useOutputFilePathMenu } from "@/shell/fileCommands/FilePathContextMenu";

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

/** A space link to this server: a plain click opens the space in the app, others follow the link. */
function ServerSpaceLink({
  path,
  conversationId,
  className,
  children,
  onClick,
  ...props
}: React.ComponentPropsWithoutRef<"a"> & { path: string; conversationId: string | undefined }) {
  const navigate = useNavigate();
  return (
    <a
      className={cn(STREAMDOWN_LINK_CLASS, className)}
      data-streamdown="link"
      {...props}
      onClick={(event) => {
        onClick?.(event);
        if (isPlainSpaceClick(event)) {
          event.preventDefault();
          navigate(path, { state: IN_APP_SPACE_OPEN });
        } else if (props.target === "_blank" && props.href) {
          followLinkWithPopupFallback(event, props.href, conversationId);
        }
      }}
    >
      {children}
    </a>
  );
}

function ChatLinkPin({
  href,
  conversationId,
  label,
  children,
}: {
  href: string | undefined;
  conversationId: string | undefined;
  label: React.ReactNode;
  children: React.ReactNode;
}) {
  const pins = usePinnedSessionLinks(conversationId);
  const url = href ? normalizePinnableUrl(href) : null;
  if (!url || !conversationId) return children;
  const link = {
    kind: "url" as const,
    target: url.href,
    label: typeof label === "string" && label.trim() ? label.trim() : shortUrlLabel(url),
  };
  const pinned = isPinned(pins, link);
  const action = `${pinned ? "Unpin" : "Pin"} ${link.label}`;
  return (
    <span className="group/pinnable-link inline">
      {children}
      <button
        type="button"
        aria-label={action}
        aria-pressed={pinned}
        title={action}
        data-testid="chat-link-pin"
        className="ml-1 inline-flex align-middle text-muted-foreground opacity-60 hover:text-foreground hover:opacity-100 focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 group-hover/pinnable-link:opacity-100"
        onClick={() => {
          const result = pinned
            ? unpinSessionLink(conversationId, link)
            : pinSessionLink(conversationId, link);
          const message = pinResultMessage(result);
          if (message) toast.error(message);
        }}
      >
        {pinned ? (
          <PinOffIcon className="size-3.5" aria-hidden />
        ) : (
          <PinIcon className="size-3.5" aria-hidden />
        )}
      </button>
    </span>
  );
}

/**
 * Anchor renderer for markdown links. A link to a workspace file, its href
 * parked on a fragment by `markWorkspaceFileLinks` and the real path moved to
 * `WORKSPACE_FILE_LINK_ATTR`, opens the FileViewer instead of navigating,
 * matching how an inline-code path behaves. Every other link (http(s), mailto,
 * in-page anchors) still carries its own href and renders as Streamdown would.
 *
 * A marked path that names no workspace file renders as plain text: its href is
 * the parked fragment, so a live link there would go nowhere.
 *
 * A marked path rendered as a link or text offers "Copy path" on right-click
 * (long-press on touch): with no href, neither the browser nor the desktop shell
 * offers to copy it.
 */
export function WorkspaceFileLink({
  href,
  children,
  className,
  title,
  node: _node,
  ...props
}: WithHastNode<React.ComponentPropsWithoutRef<"a">>) {
  const marked = (props as Record<string, unknown>)[WORKSPACE_FILE_LINK_ATTR];
  const rebasePath = useRebasePath();
  const download = props.download != null && props.download !== false;
  const projectFileScope = useContext(ProjectFileScopeContext);
  // Bare project URLs also arrive marked as workspace paths.
  const target = typeof marked === "string" ? marked : href;
  const projectHref = target
    ? (projectViewerLinkWithoutSliceKey(target) ??
      (!download && !projectFileScope
        ? projectFileContentViewerUrl(target, rebasePath)?.href
        : null) ??
      projectFileLinkWithoutSliceKey(target, "navigation"))
    : null;
  const path = typeof marked === "string" && projectHref === null ? marked : "";
  // Scopes the desktop in-app browser route to this conversation's view.
  const conversationId = useFileViewerConversationId();
  // A transcript can show its conversation before the viewer names it, so its links pin there.
  const displayedTranscriptId = useDisplayedTranscriptId();
  const pinConversationId =
    displayedTranscriptId === undefined ? conversationId : (displayedTranscriptId ?? undefined);
  const inRouter = useInRouterContext();

  if (!path) {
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
    const destination = projectHref ?? href;
    const rebased = typeof destination === "string" ? withBasePath(destination) : destination;
    const pinDestination = projectFileLinkWithoutSliceKey(target ?? "", "navigation");
    const pinHref = pinDestination ? withBasePath(pinDestination) : rebased;
    const spacePath =
      inRouter && !download && typeof rebased === "string"
        ? sameServerSpacePath(rebased, rebasePath)
        : null;
    if (spacePath) {
      return (
        <ChatLinkPin href={pinHref} conversationId={pinConversationId} label={children}>
          <ServerSpaceLink
            href={rebased}
            path={spacePath}
            conversationId={conversationId}
            className={className}
            title={title}
            {...props}
          >
            {children}
          </ServerSpaceLink>
        </ChatLinkPin>
      );
    }
    // Streamdown renders external links with target="_blank"; those need the
    // popup fallback so a click still works where new tabs can't open.
    const blankHref =
      !download && props.target === "_blank" && typeof rebased === "string" ? rebased : null;
    // An address the agent wrote as code opens on click and fetches nothing
    // first: no video player, PR label, PR status or hover card.
    const fromInlineCode = (props as Record<string, unknown>)[INLINE_CODE_URL_ATTRIBUTE] === "true";
    const pullRequest = fromInlineCode ? null : githubPullRequest(rebased);
    const video =
      !fromInlineCode && typeof href === "string" && isRemoteVideoUrl(href) ? href : null;
    const linkTitle = title ?? (pullRequest || video ? rebased : undefined);
    const onClick: React.MouseEventHandler<HTMLAnchorElement> | undefined =
      blankHref === null
        ? props.onClick
        : (event) => {
            props.onClick?.(event);
            if (event.currentTarget.hasAttribute("download")) return;
            followLinkWithPopupFallback(event, blankHref, conversationId);
          };
    const label = pullRequest ? (
      <PullRequestLinkLabel>{children === href ? pullRequest : children}</PullRequestLinkLabel>
    ) : (
      children
    );
    const link = (
      <a
        href={download && rebased ? withProjectSliceKey(rebased) : rebased}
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
        <ChatLinkPin href={pinHref} conversationId={pinConversationId} label={children}>
          <WithChatPullRequestMenu
            href={rebased}
            reference={
              fromInlineCode
                ? undefined
                : {
                    linkProps: { ...props, onClick },
                    plain: {
                      className: cn(STREAMDOWN_LINK_CLASS, className),
                      title: linkTitle,
                      attributes: STREAMDOWN_LINK_DATA,
                      children: label,
                    },
                    written: children === href ? undefined : children,
                  }
            }
          >
            {link}
          </WithChatPullRequestMenu>
        </ChatLinkPin>
      );
    }
    return (
      <>
        <ChatLinkPin href={pinHref} conversationId={pinConversationId} label={children}>
          {link}
        </ChatLinkPin>
        <MessageVideo
          src={video}
          title={typeof children === "string" ? children : "Video recording"}
        />
      </>
    );
  }

  const { [WORKSPACE_FILE_LINK_ATTR]: _path, ...rest } = props as Record<string, unknown>;
  return (
    <MarkdownFileLink
      path={path}
      className={className}
      title={title}
      {...(rest as React.ComponentPropsWithoutRef<"a">)}
    >
      {children}
    </MarkdownFileLink>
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
function WithChatPullRequestMenu(props: React.ComponentProps<typeof ChatPullRequestMenu>) {
  if (!props.resolved && (!props.href || !pullRequestLinkParts(props.href))) return props.children;
  return <ChatPullRequestMenu {...props} />;
}

function ChatPullRequestMenu({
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
  // A URL still streaming in may name another PR once it's whole, so its PR behavior waits.
  const active = !useIsStreamingText();
  // One identity per link while its text streams in, so a focused link's ⌘K target holds still.
  const pullRequest = useMemo(() => {
    if (!pullRequestsV2) return null;
    if (resolved) return resolved;
    return typeof href === "string" ? parseCodeHostPullRequestUrl(href, githubHosts) : null;
  }, [pullRequestsV2, resolved, href, githubHosts]);
  if (!pullRequest || !sessionId || isTempConvId(sessionId)) return children;
  if (!reference || !referenceScope?.hostSession || typeof href !== "string") {
    return (
      <ChatPullRequestPlainLink sessionId={sessionId} pullRequest={pullRequest} active={active}>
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
      active={active}
    />
  );
}

/** The link's own click, after the PR opens where the user chose on a plain click. */
function openedFirst(
  behavior: PullRequestReferenceLinkBehavior,
  pullRequest: CodeHostPullRequest,
  onClick: React.MouseEventHandler<HTMLAnchorElement> | undefined,
): React.MouseEventHandler<HTMLAnchorElement> {
  return (event) => {
    behavior.onClick(pullRequest, event);
    onClick?.(event);
  };
}

/** A chat PR link with no status to show: the chat's menu around it, and its click. */
function ChatPullRequestPlainLink({
  sessionId,
  pullRequest,
  active,
  children,
}: {
  sessionId: string;
  pullRequest: CodeHostPullRequest;
  /** False while its reply streams in, which leaves the link as written. */
  active: boolean;
  children: React.ReactElement<React.ComponentProps<"a">>;
}) {
  const behavior = useChatPullRequestLinkBehavior(sessionId, { active });
  const click = usePullRequestClickDescription(behavior, pullRequest, children.props.title);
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
  active,
}: {
  sessionId: string;
  hostSession: string;
  pullRequest: CodeHostPullRequest;
  href: string;
  reference: ChatPullRequestReferenceLook;
  /** False while its reply streams in: nothing is read, and it shows neither status nor card. */
  active: boolean;
}) {
  // The card reads what the session's host looks up, or the catalog where it serves one.
  const catalog = usePullRequestMetadataSession(hostSession || null);
  const looksUp =
    usePullRequestMethodServed(hostSession, "lookupPullRequest") ||
    (catalog !== null && pullRequest.provider === "github");
  const behavior = useChatPullRequestLinkBehavior(sessionId, { active });
  const click = usePullRequestClickDescription(behavior, pullRequest, reference.plain.title);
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
        settled={active}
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
  const source = workspacePath ?? src;
  const keyedSrc = typeof source === "string" ? withProjectSliceKey(source) : undefined;
  if (workspacePath && keyedSrc === workspacePath) {
    return <WorkspaceMarkdownImage path={workspacePath} alt={alt ?? ""} />;
  }
  const resolvedSrc =
    keyedSrc?.startsWith("/v1/") && keyedSrc !== source ? withBasePath(keyedSrc) : keyedSrc;
  return <ZoomableImage {...props} src={resolvedSrc} alt={alt ?? ""} />;
}

// Stable module-level override map so MessageResponse's shallow prop compare
// never sees a new `components` identity and re-parses needlessly.
/** Same pink as the composer's mention tokens, so a tag looks alike before and after send. */
const MENTION_PILL_CLASS =
  "inline-flex max-w-full items-center gap-1 rounded-[4px] bg-brand-accent/10 px-1 align-baseline text-[0.95em] leading-snug text-brand-accent no-underline ring-2 ring-brand-accent/10 hover:bg-brand-accent/20";
const PERSON_MENTION_ATTRIBUTE = "data-omnigent-person-mention";
const PERSON_MENTION_TITLE_PREFIX = "omnigent-person-mention:";
const NO_PERSON_MENTIONS: readonly PersonMentionForm[] = [];
const NO_ROLE_MENTIONS: readonly RoleMentionForm[] = [];
const ROLE_MENTION_ATTRIBUTE = "data-omnigent-role-mention";
const INLINE_CODE_URL_ATTRIBUTE = "data-omnigent-inline-code-url";
const INLINE_CODE_URL_TITLE_PREFIX = "omnigent-inline-code-url:";
type TicketMentionForm = PersonMentionForm & { roleId?: string | null };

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
export function MarkdownLink(props: WithHastNode<React.ComponentPropsWithoutRef<"a">>) {
  return (
    <InsideMarkdownLinkContext.Provider value={true}>
      <MarkdownLinkContent {...props} />
    </InsideMarkdownLinkContext.Provider>
  );
}

function MarkdownLinkContent(props: WithHastNode<React.ComponentPropsWithoutRef<"a">>) {
  const ticketReference = ticketReferenceFromHref(props.href);
  if (ticketReference) return <FactoryTicketLink reference={ticketReference} />;
  const personName = trustedPersonMentionName(props);
  if (personName !== null) {
    const node = props.node as { properties?: Record<string, unknown> } | undefined;
    const roleId = node?.properties?.[ROLE_MENTION_ATTRIBUTE];
    return (
      <PersonMentionPill
        name={personName}
        roleId={typeof roleId === "string" ? roleId : undefined}
      />
    );
  }
  const target = parseMentionPillTitle(props.title);
  if (!target) return <WorkspaceFileLink {...props} />;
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

function trustedPersonMentionName(
  props: WithHastNode<React.ComponentPropsWithoutRef<"a">>,
): string | null {
  const direct = (props as Record<string, unknown>)[PERSON_MENTION_ATTRIBUTE];
  if (typeof direct === "string" && direct) return direct;
  const node = props.node as { properties?: Record<string, unknown> } | undefined;
  const property = node?.properties?.[PERSON_MENTION_ATTRIBUTE];
  return typeof property === "string" && property ? property : null;
}

/** A person or role tagged in a ticket comment. */
function PersonMentionPill({ name, roleId }: { name: string; roleId?: string }) {
  return (
    <span
      data-testid={roleId ? "role-mention-pill" : "person-mention-pill"}
      className={cn(MENTION_PILL_CLASS, "cursor-default align-middle leading-5")}
    >
      <FactoryAvatar name={name} colorKey={roleId} className="size-3.5" />@{name}
    </span>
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
//   The `](url)` tail of an http(s) link is not counted: it only fills an
//   href and is never laid out. Bare URLs, images and link text still count.
// `MAX_PLAINTEXT_DISPLAY_LENGTH`: hard cap on what we paint even as plain text,
//   so a multi-MB payload can't blow up the DOM; the rest is elided.
const MAX_MARKDOWN_TEXT_LENGTH = 50_000;
const MAX_UNBROKEN_TOKEN_LENGTH = 5_000;
const MAX_PLAINTEXT_DISPLAY_LENGTH = 200_000;
const MAX_PARSED_LINK_TAILS = 200;
const MAX_PARSED_DELIMITERS = 2_000;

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
 * `text` must be exactly what the renderer gets, math delimiters already
 * normalized to `$$`. `maxLength` replaces the total-size bound for callers
 * that limit document size themselves.
 */
export function isPathologicalText(
  text: string,
  {
    allowLongTokens = false,
    maxLength = MAX_MARKDOWN_TEXT_LENGTH,
  }: { allowLongTokens?: boolean; maxLength?: number } = {},
): boolean {
  if (text.length > maxLength) return true;
  if (longestUnbrokenRun(text) <= MAX_UNBROKEN_TOKEN_LENGTH) return false;
  if (text.length > MAX_MARKDOWN_TEXT_LENGTH) return true;
  // Math lays out its whole source unbroken, link syntax included.
  if (text.includes("$$")) return true;
  // Reject known parser-amplification shapes before parsing.
  if ((text.match(/\]\(<?https?:\/\//gi)?.length ?? 0) > MAX_PARSED_LINK_TAILS) return true;
  if ((text.match(/[[\]*_`~<|]/g)?.length ?? 0) > MAX_PARSED_DELIMITERS) return true;
  // Project previews wrap long tokens, but still need the parser guards above.
  if (allowLongTokens) return false;
  // Only parse when cutting every `](http…` tail, link or not, could bring the runs under the limit.
  const linkTailsCut = text.replace(/\]\(<?https?:\/\/\S*/gi, "");
  if (longestUnbrokenRun(linkTailsCut) > MAX_UNBROKEN_TOKEN_LENGTH) return true;
  try {
    return longestUnbrokenRun(withoutLinkDestinations(text)) > MAX_UNBROKEN_TOKEN_LENGTH;
  } catch {
    return true;
  }
}

/** Exported only so tests can count parses. */
export const linkDestinationParser = unified().use(remarkParse).use(remarkGfm);

interface PositionedNode {
  type: string;
  url?: string;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: PositionedNode[];
}

/**
 * `text` with each inline http(s) link's `](url "title")` tail cut out. Throws
 * when a link lacks source offsets, so the caller fails closed.
 */
function withoutLinkDestinations(text: string): string {
  const cuts: [number, number][] = [];
  const visit = (node: PositionedNode) => {
    const lastChild = node.children?.at(-1);
    if (node.type === "link" && lastChild && /^https?:\/\//i.test(node.url ?? "")) {
      const from = lastChild.position?.end.offset;
      const to = node.position?.end.offset;
      if (from === undefined || to === undefined) throw new Error("link without offsets");
      // An autolink's cut is empty, or its closing `>`, which isn't laid out either.
      cuts.push([from, to]);
      return;
    }
    node.children?.forEach(visit);
  };
  visit(linkDestinationParser.parse(text) as PositionedNode);
  let kept = "";
  let at = 0;
  for (const [from, to] of cuts) {
    kept += text.slice(at, from);
    at = to;
  }
  return kept + text.slice(at);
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
  tagName?: string;
  properties?: Record<string, unknown>;
  value?: string;
  children?: MarkdownNode[];
}

interface MarkdownTextNode extends MarkdownNode {
  value?: string;
  data?: { hName?: string; hProperties?: Record<string, string> };
  url?: string;
  title?: string | null;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function personMentionTitle(marker: string, label: string): string {
  return `${marker}${label}`;
}

/** Match trusted mentions with the same boundaries and ambiguity rules as their chips. */
export function ticketMentionMatcher(forms: readonly TicketMentionForm[]) {
  const orderedForms = [...forms].sort((left, right) => right.form.length - left.form.length);
  const labels = orderedForms.map((mention) => ({
    mention,
    pattern: new RegExp(`^${escapeRegExp(mention.form)}$`, "iu"),
  }));
  const invalidPrefix = /[\p{L}\p{N}_@]/iu;
  const pattern = new RegExp(
    `@(${orderedForms
      .map(({ form }) => escapeRegExp(form))
      .join("|")})(?![\\p{L}\\p{N}_]|[.+@-]+[\\p{L}\\p{N}_])`,
    "giu",
  );
  return (value: string) => {
    const result: { start: number; end: number; mention: TicketMentionForm }[] = [];
    pattern.lastIndex = 0;
    for (let match = pattern.exec(value); match; match = pattern.exec(value)) {
      const index = match.index;
      // Two code units keep a preceding Unicode pair intact.
      const precedingCharacter = [...value.slice(Math.max(0, index - 2), index)].pop() ?? "";
      if (invalidPrefix.test(precedingCharacter)) {
        // A rejected longer form can contain another mention with a valid boundary.
        pattern.lastIndex = index + 1;
        continue;
      }
      const form = match[1];
      const candidates = form ? labels.filter((candidate) => candidate.pattern.test(form)) : [];
      const roles = candidates.filter(({ mention }) => mention.roleId !== undefined);
      if (roles.length > 1) continue;
      const mention = (roles[0] ?? candidates[0])?.mention;
      if (!mention) continue;
      if (mention.roleId === null) continue;
      result.push({ start: index, end: index + match[0].length, mention });
    }
    return result;
  };
}

/** Turn trusted roster and person forms into links for non-clickable mention chips. */
function remarkPersonMentions(forms: readonly TicketMentionForm[], marker: string) {
  const matches = ticketMentionMatcher(forms);
  const mentionNodes = (value: string): MarkdownTextNode[] => {
    const result: MarkdownTextNode[] = [];
    let offset = 0;
    for (const { start: index, end, mention } of matches(value)) {
      const { label } = mention;
      if (index > offset) result.push({ type: "text", value: value.slice(offset, index) });
      result.push({
        type: "link",
        url: "#mention",
        title: personMentionTitle(marker, String(forms.indexOf(mention))),
        children: [{ type: "text", value: `@${label}` }],
      });
      offset = end;
    }
    if (offset < value.length) result.push({ type: "text", value: value.slice(offset) });
    return result;
  };
  const visit = (node: MarkdownTextNode) => {
    if (["code", "inlineCode", "link", "linkReference", "definition", "html"].includes(node.type))
      return;
    if (!node.children) return;
    for (let index = 0; index < node.children.length; index += 1) {
      const child = node.children[index] as MarkdownTextNode;
      if (child.type === "text" && child.value?.includes("@")) {
        const replacements = mentionNodes(child.value);
        node.children.splice(index, 1, ...replacements);
        index += replacements.length - 1;
      } else {
        visit(child);
      }
    }
  };
  return visit;
}

/** Hand trusted mention links to the person renderer after sanitizing strips custom attributes. */
function rehypePersonMentions(forms: readonly TicketMentionForm[], marker: string) {
  const titles = new Map(
    forms.map((mention, index) => [personMentionTitle(marker, String(index)), mention]),
  );
  const visit = (node: MarkdownNode) => {
    if (node.tagName === "a") {
      const title = node.properties?.title;
      const mention = typeof title === "string" ? titles.get(title) : undefined;
      const label = mention?.label;
      const child = node.children?.[0] as MarkdownTextNode | undefined;
      if (
        label &&
        node.properties?.href === "#mention" &&
        node.children?.length === 1 &&
        child?.type === "text" &&
        child.value === `@${label}`
      ) {
        node.properties = {
          [PERSON_MENTION_ATTRIBUTE]: label,
          ...(mention?.roleId ? { [ROLE_MENTION_ATTRIBUTE]: mention.roleId } : {}),
        };
        return;
      }
    }
    node.children?.forEach(visit);
  };
  return visit;
}

/**
 * Wrap inline code that is exactly one web address in a link titled `marker`, so
 * {@link rehypeInlineCodeUrlLinks} can tell it from a written link. Fenced code and
 * code already inside a Markdown or rendered raw HTML link stay literal.
 */
function remarkInlineCodeUrls(marker: string, literalHtml: boolean) {
  const visit = (node: MarkdownTextNode) => {
    if (!node.children || ["link", "linkReference", "definition"].includes(node.type)) return;
    // Raw HTML shown as text wraps nothing, so it can't put code inside a link.
    const insideOpaqueHtml = literalHtml ? undefined : createOpaqueHtmlTracker();
    node.children = node.children.map((child: MarkdownTextNode) => {
      if (insideOpaqueHtml?.(child)) return child;
      if (child.type !== "inlineCode") {
        visit(child);
        return child;
      }
      const href = inlineCodeUrlHref(child.value ?? "");
      if (!href) return child;
      const link: MarkdownTextNode & { position?: unknown } = {
        type: "link",
        url: href,
        title: marker,
        children: [child],
      };
      if ("position" in child) link.position = child.position;
      return link;
    });
  };
  return visit;
}

/** Swap the marker title for an attribute once sanitizing has vetted the link. */
function rehypeInlineCodeUrlLinks(marker: string) {
  const visit = (node: MarkdownNode) => {
    if (node.properties?.title === marker) {
      const { title: _title, ...properties } = node.properties;
      const onlyChild = node.children?.length === 1 ? node.children[0] : undefined;
      node.properties =
        node.tagName === "a" && onlyChild?.tagName === "code"
          ? { ...properties, [INLINE_CODE_URL_ATTRIBUTE]: "true" }
          : properties;
    }
    node.children?.forEach(visit);
  };
  return visit;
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
 * instead of collapsing to spaces per CommonMark. Used for user bubbles
 * (people type multi-line messages without blank-line paragraph separators)
 * and assistant text (terminal-style harnesses emit •-bullet lines single-
 * newline separated). NOTE: Streamdown's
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
 *
 * `maxMarkdownLength` lets a document viewer that caps file size itself render
 * longer text as Markdown; chat keeps the default bound.
 */
export function FilePathAwareMessageResponse({
  children,
  breaks = false,
  literalHtml = false,
  allowLongTokens = false,
  leadingCommand,
  isStreaming = false,
  linkPullRequestRefs = false,
  linkFactoryTicketRefs = false,
  personMentions = NO_PERSON_MENTIONS,
  roleMentions = NO_ROLE_MENTIONS,
  maxMarkdownLength,
  components: componentOverrides,
  rehypePluginsAfterSanitizing,
  ...props
}: React.ComponentProps<typeof MessageResponse> & {
  breaks?: boolean;
  literalHtml?: boolean;
  allowLongTokens?: boolean;
  linkPullRequestRefs?: boolean | PullRequestRefOptions;
  linkFactoryTicketRefs?: boolean;
  personMentions?: readonly PersonMentionForm[];
  roleMentions?: readonly RoleMentionForm[];
  leadingCommand?: string;
  maxMarkdownLength?: number;
}) {
  const outputPathMenu = useOutputFilePathMenu();
  const ticketScope = useFactoryTicketLinks();
  const ticketProjectId = linkFactoryTicketRefs ? ticketScope?.projectId : undefined;
  const mentionForms = useMemo(
    () => [...roleMentions, ...personMentions.map(({ form, label }) => ({ form, label }))],
    [roleMentions, personMentions],
  );
  const components = useMemo(() => {
    const defaults =
      leadingCommand === undefined ? FILE_PATH_AWARE_COMPONENTS : LEADING_COMMAND_COMPONENTS;
    return componentOverrides ? { ...defaults, ...componentOverrides } : defaults;
  }, [leadingCommand, componentOverrides]);
  const [videoRow, setVideoRow] = useState<HTMLElement | null>(null);
  const personMentionMarker = useMemo(() => `${PERSON_MENTION_TITLE_PREFIX}${randomUUID()}:`, []);
  const inlineCodeUrlMarker = useMemo(() => `${INLINE_CODE_URL_TITLE_PREFIX}${randomUUID()}`, []);

  // Extend (don't replace) Streamdown's defaults so remark-gfm survives.
  const remarkPlugins = useMemo(
    () => [
      ...Object.values(defaultRemarkPlugins),
      [remarkInlineCodeUrls, inlineCodeUrlMarker, literalHtml] as [
        typeof remarkInlineCodeUrls,
        string,
        boolean,
      ],
      // Before the leading command split: PR splitting rebuilds text nodes, which
      // would drop its `kbd` tag, and its new nodes have no source position.
      ...(linkPullRequestRefs
        ? [
            [
              remarkPullRequestRefs,
              {
                ...(typeof linkPullRequestRefs === "object" ? linkPullRequestRefs : {}),
                ...(mentionForms.length > 0
                  ? { protectedRanges: ticketMentionMatcher(mentionForms) }
                  : {}),
              },
            ] as [typeof remarkPullRequestRefs, PullRequestRefOptions],
          ]
        : []),
      ...(mentionForms.length > 0
        ? [
            [remarkPersonMentions, mentionForms, personMentionMarker] as [
              typeof remarkPersonMentions,
              readonly TicketMentionForm[],
              string,
            ],
          ]
        : []),
      ...(ticketProjectId ? [remarkFactoryTicketReferences] : []),
      ...(literalHtml ? [remarkHtmlAsText] : []),
      ...(leadingCommand !== undefined
        ? [[remarkLeadingCommand, leadingCommand] as [typeof remarkLeadingCommand, string]]
        : []),
      ...(breaks ? [remarkBreaks] : []),
    ],
    [
      breaks,
      literalHtml,
      linkPullRequestRefs,
      ticketProjectId,
      mentionForms,
      personMentionMarker,
      inlineCodeUrlMarker,
      leadingCommand,
    ],
  );
  const finalRehypePlugins = useMemo(
    () => [
      [rehypeInlineCodeUrlLinks, inlineCodeUrlMarker] as [typeof rehypeInlineCodeUrlLinks, string],
      ...(mentionForms.length > 0
        ? [
            [rehypePersonMentions, mentionForms, personMentionMarker] as [
              typeof rehypePersonMentions,
              readonly TicketMentionForm[],
              string,
            ],
          ]
        : []),
      ...(rehypePluginsAfterSanitizing ?? []),
    ],
    [mentionForms, personMentionMarker, inlineCodeUrlMarker, rehypePluginsAfterSanitizing],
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
  // It checks the throttled text, the exact string the renderer gets, so its
  // parse runs at most once per throttle window.
  const pathological = useMemo(
    () =>
      isString &&
      isPathologicalText(throttledText, { allowLongTokens, maxLength: maxMarkdownLength }),
    [isString, throttledText, allowLongTokens, maxMarkdownLength],
  );
  if (pathological) {
    return <PlainTextFallback text={children as string} className={props.className} />;
  }

  return (
    <MessageVideoRowContext.Provider value={videoRow}>
      <div className="contents" onContextMenu={outputPathMenu.onContextMenu}>
        <MessageResponse
          // Streamdown's memo ignores plugin changes, so a command published after
          // the first render needs a fresh tree.
          key={`${leadingCommand ?? ""}:${mentionForms.map((mention) => JSON.stringify(mention)).join("|")}${ticketProjectId ? `:${ticketProjectId}` : ""}`}
          {...props}
          components={components}
          remarkPlugins={remarkPlugins}
          rehypePluginsAfterSanitizing={finalRehypePlugins}
          markFileLinks
          // The shown text can trail the latest by one interval after the stream ends.
          isStreaming={isStreaming || throttledText !== normalizedText}
        >
          {isString ? throttledText : children}
        </MessageResponse>
        {outputPathMenu.menu}
      </div>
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
  allowLongTokens,
  personMentions,
  roleMentions,
  linkPullRequestRefs,
  maxMarkdownLength,
}: {
  children: string;
  className?: string;
  components?: React.ComponentProps<typeof MessageResponse>["components"];
  allowWorkspaceImages?: boolean;
  allowLongTokens?: boolean;
  personMentions?: readonly PersonMentionForm[];
  roleMentions?: readonly RoleMentionForm[];
  linkPullRequestRefs?: boolean | PullRequestRefOptions;
  maxMarkdownLength?: number;
}) {
  return (
    <FilePathAwareMessageResponse
      mode="static"
      breaks
      literalHtml
      components={components}
      allowWorkspaceImages={allowWorkspaceImages}
      allowLongTokens={allowLongTokens}
      personMentions={personMentions}
      roleMentions={roleMentions}
      linkPullRequestRefs={linkPullRequestRefs}
      maxMarkdownLength={maxMarkdownLength}
      className={cn(PROSE_MARKDOWN_CLASS, className)}
    >
      {children}
    </FilePathAwareMessageResponse>
  );
}
