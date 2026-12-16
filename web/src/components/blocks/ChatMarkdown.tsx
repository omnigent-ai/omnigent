// Markdown rendering for chat text: assistant bubbles, user bubbles, and any
// other surface that shows agent-authored markdown.
//
// Two affordances beyond plain markdown, both routing to the FileViewer so a
// file the agent names is one click away:
//
//   1. Inline-code paths (`` `src/App.tsx` ``): see `WorkspacePathInlineCode`.
//   2. Markdown links whose href is a file path: see `WorkspaceFileLink`.
//
// Lives apart from `BlockRenderer` so approval cards can render agent markdown
// without importing the block dispatcher that renders them.

import type React from "react";
import { useInRouterContext } from "react-router-dom";
import { Link } from "@/lib/routing";
import { cloneElement, createContext, useContext, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import {
  BotIcon,
  CopyIcon,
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
  INLINE_CODE_LINE_NOTE_ATTR,
  markProseFileReferences,
  PROSE_FILE_REFERENCE_TAG,
  sameServerSessionPath,
  WORKSPACE_FILE_LINK_ATTR,
  WORKSPACE_IMAGE_ATTR,
} from "@/components/ai-elements/streamdown-security";
import {
  bareFileName,
  type FileCitation,
  type FileReferenceSource,
  inlineCodePathText,
  parseFileReference,
  shortFileCitationLabel,
  splitFileCitation,
} from "@/lib/fileReferences";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { WorkspaceMarkdownImage } from "./WorkspaceMarkdownImage";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { ZoomableImage } from "@/components/ImageLightbox";
import { COMMAND_TOKEN_CLASS } from "@/components/composer/commandToken";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { VideoPlayer, type VideoPlayerProps } from "@/components/VideoPlayer";
import { isRemoteVideoUrl, isVideoFile } from "@/lib/video";
import { useThrottledValue } from "@/hooks/useThrottledValue";
import { withBasePath } from "@/lib/basePath";
import { copyText } from "@/lib/clipboard";
import { absoluteWorkspacePath } from "@/lib/composerContext";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import { requestSandboxWake } from "@/hooks/useSandboxAutoWake";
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
import {
  useChangedPathsNamed,
  useFileViewer,
  useFileViewerConversationId,
  useFolderOpener,
  useIsChangedPath,
  useWorkspaceSandboxResumable,
  useChatLinkWorkspacePaths,
} from "@/shell/FileViewerContext";
import {
  climbFromWorkspaceRoot,
  findWorkspaceFilesNamed,
  looksLikeWorkspaceFilePath,
  resolveChatFilePath,
  useWorkspaceFileExists,
  useWorkspaceServeable,
} from "@/hooks/useWorkspaceChangedFiles";
import {
  type PullRequestInfo,
  pullRequestInfoQueryKey,
  usePullRequestInfoSnapshot,
} from "@/hooks/usePullRequests";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  sessionGithubHosts,
  sessionPullRequestTarget,
} from "@/lib/pullRequestReferences/reference";
import { type CodeHostPullRequest, parseCodeHostPullRequestUrl } from "@/lib/codeHosts";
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
import { showToast } from "@/components/ui/toast";
import { FactoryAvatar } from "@/projectHome/FactoryAvatar";
import { FileCommandMenuItem } from "@/shell/fileCommands/FileCommandMenuItem";
import { type FileCommandTarget, useFileCommandTarget } from "@/shell/fileCommands/target";
import { useFileCommandsForTarget } from "@/shell/fileCommands/useFileCommands";
import { useFileActionHostMounted } from "@/shell/fileCommands/fileActionStore";

// Streamdown hands each component override the source hast node alongside the
// element's own props. Overrides here spread their props onto a DOM element, so
// they destructure `node` away first. Left in, it renders as a literal
// node="[object Object]" attribute.
type WithHastNode<T> = T & { node?: unknown };

/** What the chat renderers know about a cited path's openability. */
interface WorkspaceFileOpener {
  /**
   * Click handler opening the file in the FileViewer (or an explicitly linked
   * folder in the Files tree), or null when the text isn't openable (no
   * FileViewer, unresolvable path, or no such file).
   */
  open: (() => void) | null;
  /**
   * True when the path is *definitively* not openable — resolution rejected
   * it outright (traversal segments, the root itself, …), or a parent
   * listing genuinely completed without finding it. False while the check is
   * still in flight, skipped, errored, or waiting on the workspace root, so
   * a link renderer can distinguish "known dead" (give the user feedback)
   * from "not verified yet" (stay inert).
   */
  unopenable: boolean;
  /** The path resolution produced, for feedback messaging; "" when none. */
  resolvedPath: string;
  /** Clipboard path: host-absolute when the root is known, else the cited path. */
  copyPath: string;
  /** True when `open` shows a folder in the Files tree rather than a file. */
  isFolder: boolean;
  /** What its file actions act on: the resolved path; null when the cited path doesn't resolve. */
  targetPath: string | null;
  /** False while `open` rests only on a resumable sandbox, before a listing confirms the file. */
  verified: boolean;
}

// Distinct text references checked per text block (one Markdown text), so a long
// reply lists a bounded set of folders.
const MAX_PROSE_REFERENCES_PER_TEXT_BLOCK = 20;

/** Admits a text block's first distinct text references, in reading order, up to the cap. */
function createProseReferenceBudget(): (text: string) => boolean {
  const admitted = new Set<string>();
  return (text) => {
    if (admitted.size < MAX_PROSE_REFERENCES_PER_TEXT_BLOCK) admitted.add(text);
    return admitted.has(text);
  };
}

/**
 * The text block's reference budget. Set only where `chat_prose_file_references`
 * is on, so it is also that feature's gate for everything the opener adds.
 */
const ProseReferenceBudgetContext = createContext<((text: string) => boolean) | null>(null);

/**
 * Resolves `text` to an openable file, returning the click handler that opens
 * it in the FileViewer plus the openability verdict. Shared by the
 * inline-code, link and text renderers so all judge a path the same way.
 */
function useWorkspaceFileOpener(
  text: string,
  source: FileReferenceSource = "code",
  // A position cited outside the path text, e.g. `(lines 10–12)` after inline code.
  notedPosition: FileCitation | null = null,
): WorkspaceFileOpener {
  const explicitLink = source === "link";
  const openFile = useFileViewer();
  const openFolder = useFolderOpener();
  const isChangedPath = useIsChangedPath();
  const changedPathsNamed = useChangedPathsNamed();
  const conversationId = useFileViewerConversationId();
  const sandboxResumable = useWorkspaceSandboxResumable();
  const { root, home } = useChatLinkWorkspacePaths();
  const serveable = useWorkspaceServeable(conversationId);
  const queryClient = useQueryClient();
  // Gates what bare names add here: a root listing, changed-file names, a click search.
  const proseReferences = useContext(ProseReferenceBudgetContext) !== null;
  const streaming = useIsStreamingText();

  // Agents cite a file with the position they mean, `docs/notes.md:12` or
  // `:12:7`. The position is not part of the filename, so no such path is ever
  // in the changed-files list or on disk; drop it before resolving, but keep
  // the line so the viewer can land on the cited change. The link shows the file
  // name and position; the full citation stays its accessible name.
  const reference = parseFileReference(text, source);
  const citation = reference?.citation ?? splitFileCitation(text);
  const position = citation.hasPosition ? citation : notedPosition;
  const citedLine = position?.line ?? null;
  // A trailing slash (`docs/`) can only name a folder, never a changed or listed file.
  const folderHint = reference?.folderHint ?? false;
  // A diff-prefixed path (`b/src/app.ts`) may also mean its unprefixed form.
  const [literal = citation.path, unprefixed] = reference?.candidates ?? [];
  // Collapse absolute / "~"-relative / "../" forms onto a workspace-relative
  // path (matching the changed-files list and relative filesystem routes), or
  // keep an outside-workspace path host-absolute — the FileViewer opens both.
  // null = unresolvable (not a path, the root itself, interior traversal, "~"
  // with no home, …) → never a link.
  const resolve = (path: string | undefined) => {
    const climbed = reference && path ? climbFromWorkspaceRoot(path, root) : null;
    return climbed ? resolveChatFilePath(climbed, root, home) : null;
  };
  // Only relative paths can be in the changed-files list (it speaks
  // workspace-relative); an outside-workspace absolute is never a change.
  const isChangedFile = (path: string | undefined) =>
    !folderHint && !!path && !path.startsWith("/") && isChangedPath(path);

  // A bare file name (`cli_auth.py:753`) may name a file anywhere in the workspace.
  // It is looked up only once its reply has finished streaming in.
  const bareName = proseReferences && reference ? bareFileName(reference) : null;
  const lookUpName = bareName !== null && !streaming;

  const literalResolution = resolve(literal);
  const literalChanged = isChangedFile(literalResolution?.path);
  // A slash-ended folder name earns a listing; with a space it is a command (`mypy src/`).
  const folderShaped = folderHint && !/\s/.test(literal);
  const { exists, isDirectory, settled } = useWorkspaceFileExists(
    conversationId,
    openFile && literalResolution && !literalChanged ? literalResolution.path : null,
    explicitLink ||
      folderShaped ||
      source === "prose" ||
      lookUpName ||
      (literalResolution?.trusted ?? false) ||
      isVideoFile(literal),
  );
  // The unprefixed form is taken only from the changed-files list, once the
  // literal path is known absent, so a shown link never changes its target.
  const literalAbsent = !literalChanged && settled && !exists && !isDirectory;
  const unprefixedResolution = literalAbsent ? resolve(unprefixed) : null;
  const unprefixedChanged = isChangedFile(unprefixedResolution?.path);
  // A bare name not at the root opens the one changed file of that name, as the live
  // changed-files list has it, so that target follows the list.
  const namedChanges = lookUpName && literalAbsent ? changedPathsNamed(bareName) : [];
  const namedChange = namedChanges.length === 1 ? namedChanges[0] : null;
  const resolution = unprefixedChanged
    ? unprefixedResolution
    : namedChange
      ? { path: namedChange, trusted: true }
      : literalResolution;
  const cited = unprefixedChanged && unprefixed ? unprefixed : literal;
  const isChanged = literalChanged || unprefixedChanged || namedChange !== null;
  const linkPath = resolution?.path ?? null;
  const copyPath = linkPath === null ? cited : (absoluteWorkspacePath(linkPath, root) ?? linkPath);
  // Only paths accepted by the resolver get shared file actions.
  const targetPath = linkPath;

  // Keep recognized paths actionable while verification is pending or the
  // resumable sandbox cannot serve them; request a wake only on activation.
  // A folder, a diff-prefixed path, a text path or a bare name waits for verification instead.
  const canOpenWithoutVerifiedListing =
    !!linkPath &&
    !folderHint &&
    !unprefixed &&
    source !== "prose" &&
    (explicitLink || !bareName) &&
    sandboxResumable &&
    (!settled || serveable !== true) &&
    (explicitLink ||
      resolution?.trusted === true ||
      looksLikeWorkspaceFilePath(cited) ||
      isVideoFile(cited));

  const openAt = (path: string) => {
    if (!openFile) return;
    if (citedLine === null) {
      openFile(path);
    } else {
      openFile(path, {
        line: citedLine,
        ...(position?.column ? { column: position.column } : {}),
        ...(position?.endLine ? { endLine: position.endLine } : {}),
      });
    }
  };

  // The Files tree navigates by host-absolute path.
  if (openFolder && isDirectory && linkPath && copyPath.startsWith("/")) {
    return {
      open: () => openFolder(copyPath),
      unopenable: false,
      resolvedPath: linkPath,
      copyPath,
      isFolder: true,
      targetPath,
      verified: true,
    };
  }

  // Nothing free placed a bare name, so a click searches the workspace for it, never
  // waking it. Outside a link it needs a position (`cli_auth.py:753`): `console.log` isn't a file.
  const searchName =
    lookUpName &&
    literalAbsent &&
    namedChanges.length === 0 &&
    serveable !== false &&
    (explicitLink || position !== null)
      ? bareName
      : null;
  if (openFile && conversationId && searchName) {
    const searchAndOpen = async () => {
      const found = await findWorkspaceFilesNamed(queryClient, conversationId, searchName).catch(
        () => null,
      );
      if (found?.complete && found.paths.length === 1) openAt(found.paths[0]);
      else showToast(fileNameSearchMiss(searchName, found));
    };
    return {
      open: () => void searchAndOpen(),
      unopenable: false,
      resolvedPath: "",
      copyPath: searchName,
      isFolder: false,
      targetPath: null,
      verified: false,
    };
  }

  if (
    !openFile ||
    !linkPath ||
    !(isChanged || (exists && !folderHint) || canOpenWithoutVerifiedListing)
  ) {
    // An absolute / "~"- / "../"-relative citation is unjudgeable until the
    // workspace root is known — resolution returning null then means "not
    // yet", not "never"; it self-resolves once the environment metadata loads.
    const rootPending = root === null && /^(?:\/|~|\.\.\/)/.test(cited);
    return {
      open: null,
      // Without a FileViewer nothing could ever open, so "unopenable" would
      // be noise; with one, a hard-rejected resolution is final immediately
      // and a resolved path is final once its existence check settles with a
      // completed listing (skipped/pending/errored checks stay unverified).
      unopenable:
        !!openFile && !rootPending && (linkPath === null || (settled && !exists && !isDirectory)),
      resolvedPath: linkPath ?? "",
      copyPath,
      isFolder: false,
      targetPath,
      verified: false,
    };
  }
  return {
    open: () => {
      if (sandboxResumable && serveable !== true && conversationId) {
        requestSandboxWake(conversationId);
      }
      openAt(linkPath);
    },
    unopenable: false,
    resolvedPath: linkPath,
    copyPath,
    isFolder: false,
    targetPath,
    verified: isChanged || (exists && !folderHint),
  };
}

/** Why a click search for a bare file name opened nothing; null when it couldn't run. */
function fileNameSearchMiss(
  name: string,
  found: { paths: string[]; complete: boolean } | null,
): string {
  if (!found) return `Can't open ${name}: the workspace couldn't be searched.`;
  if (found.paths.length > 1)
    return `Can't open ${name}: several files in this workspace have that name.`;
  if (!found.complete) return `Can't open ${name}: the workspace search didn't finish.`;
  return `Can't open ${name}: no file of that name was found in this workspace.`;
}

/**
 * Inline-`code` renderer that turns workspace file paths (e.g.
 * `` `src/components/App.tsx` ``) into clickable links opening the FileViewer.
 *
 * The span's text is first collapsed to a workspace-relative path: an
 * absolute (`/home/u/ws/foo.md`) or home-relative (`~/ws/foo.md`) path under
 * the workspace root is stripped down to its relative form so it matches the
 * changed-files list and the filesystem API (both speak relative paths);
 * absolute/`~` paths outside the root resolve to null and never linkify.
 *
 * That relative path is then linkified when it is either (a) a known
 * agent-changed file — resolved synchronously, the fast path, and the only
 * path that may be an uncommitted/deleted file — or (b) a path-shaped string
 * that the filesystem API confirms points at a real file in the workspace.
 * Everything else (prose-y inline code, non-existent paths) falls back to a
 * styled `<code>` matching Streamdown's default inline appearance. A link
 * displays only the file name and cited position; the full text the agent
 * wrote stays its accessible name and hover title.
 *
 * Rendered by Streamdown as a real component (via the `inlineCode` slot), so
 * it may call hooks: the existence query re-renders this span when it settles,
 * independent of whether `MessageResponse` re-renders its parent.
 */
function WorkspacePathInlineCode({
  children: codeChildren,
  className,
  node: _node,
  [INLINE_CODE_LINE_NOTE_ATTR]: lineNote,
  ...codeProps
}: WithHastNode<React.ComponentPropsWithoutRef<"code">> & {
  [INLINE_CODE_LINE_NOTE_ATTR]?: string;
}) {
  const text = typeof codeChildren === "string" ? codeChildren : "";
  const notedPosition = lineNote ? splitFileCitation(lineNote) : null;
  // A backtick span is prose by default (`git status`, `useState`), so a
  // non-openable one just stays styled inline code — only an explicit
  // markdown link (WorkspaceFileLink) earns dead-path feedback.
  const { open: openWorkspaceFile, verified } = useWorkspaceFileOpener(text, "code", notedPosition);

  if (openWorkspaceFile) {
    const shortLabel = shortFileCitationLabel(inlineCodePathText(text));
    // Rendered as an inline <code> (not a <button>): a button is laid out as
    // an atomic inline-block, so a long path can't break across lines and
    // drops below the list marker as a whole unit. An inline <code> flows and
    // wraps like the surrounding text; role/tabIndex/keydown restore the
    // button semantics.
    return (
      <code
        role="button"
        tabIndex={0}
        data-streamdown="inline-code"
        // Keep the base inline-code class/props (merge, don't replace) so the
        // link only adds the underline affordance on top of Streamdown's
        // styling and any caller-provided attributes survive.
        className={cn(
          "font-mono text-ui text-link underline decoration-dotted underline-offset-2 transition-colors cursor-pointer",
          className,
        )}
        aria-label={shortLabel ? text : undefined}
        title={shortLabel ? text : undefined}
        data-unverified={verified ? undefined : ""}
        onClick={openWorkspaceFile}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            openWorkspaceFile();
          }
        }}
        {...codeProps}
      >
        {shortLabel ?? codeChildren}
      </code>
    );
  }
  // Match Streamdown's default inline-code styling so non-path inline code
  // looks unchanged.
  return (
    <code
      className={cn("rounded bg-muted px-1.5 py-0.5 font-mono text-ui", className)}
      data-streamdown="inline-code"
      {...codeProps}
    >
      {codeChildren}
    </code>
  );
}

// Streamdown's own anchor styling and marker attribute. Overriding the `a`
// slot replaces its link component wholesale, so both must be reproduced here:
// index.css keys the pointer cursor and the table-cell `overflow-wrap` rule
// (which stops a link-only table column collapsing to ~2ch) on the attribute.
const STREAMDOWN_LINK_CLASS = "wrap-anywhere font-medium text-link underline";
/** What Streamdown marks its links with, which the chat's link styles select. */
const STREAMDOWN_LINK_DATA = { "data-streamdown": "link" };

/**
 * A file path or bare file name written in a message's text, wrapped by
 * `markProseFileReferences`: a link once it is found, else the text as written.
 */
function ProseFileReference({ children }: { children?: React.ReactNode; node?: unknown }) {
  const text = typeof children === "string" ? children : "";
  const admit = useContext(ProseReferenceBudgetContext);
  // Nothing is checked while the reply streams in, so a half-written path lists nothing.
  const streaming = useIsStreamingText();
  const checked = !streaming && !!admit?.(text);
  const { open, copyPath, targetPath, isFolder, verified } = useWorkspaceFileOpener(
    checked ? text : "",
    "prose",
  );
  if (!open) return children;
  return (
    <FileLinkContextMenu
      copyPath={copyPath}
      targetPath={targetPath}
      directory={isFolder}
      onOpen={open}
    >
      <span
        role="button"
        tabIndex={0}
        data-streamdown="link"
        data-unverified={verified ? undefined : ""}
        className={cn(STREAMDOWN_LINK_CLASS, "cursor-pointer decoration-dotted underline-offset-2")}
        onClick={open}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            open();
          }
        }}
      >
        {children}
      </span>
    </FileLinkContextMenu>
  );
}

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
  const path = typeof marked === "string" ? marked : "";
  const {
    open: openWorkspaceFile,
    unopenable,
    resolvedPath,
    copyPath,
    isFolder,
    targetPath,
    verified,
  } = useWorkspaceFileOpener(path, "link");
  // Scopes the desktop in-app browser route to this conversation's view.
  const conversationId = useFileViewerConversationId();
  const { root, home } = useChatLinkWorkspacePaths();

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
        <ChatLinkPin href={rebased} conversationId={conversationId} label={children}>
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
        </ChatLinkPin>
      );
    }
    return (
      <>
        <ChatLinkPin href={rebased} conversationId={conversationId} label={children}>
          {link}
        </ChatLinkPin>
        <MessageVideo
          src={video}
          title={typeof children === "string" ? children : "Video recording"}
        />
      </>
    );
  }

  // Marked but not an openable file. Never leave a link on the parked
  // fragment — it would navigate nowhere.
  if (!openWorkspaceFile) {
    // Known dead (the path failed to resolve, or the existence check settled
    // without finding it): keep a visible, activatable affordance that
    // explains itself. Hover shows the path (desktop); activating it explains
    // why nothing opens — which is all the feedback a touch user can get,
    // where a silent non-link reads as "tapping does nothing".
    if (unopenable) {
      // Two distinct dead ends: a path the resolver rejected outright was
      // never searched (claiming it "wasn't found" would be false), while a
      // resolved path genuinely came up absent from its parent listing.
      const explain = () =>
        showToast(
          resolvedPath
            ? `Can't open ${resolvedPath}: it wasn't found in this session's reachable filesystem.`
            : `Can't open ${path}: it doesn't resolve to an openable file path.`,
        );
      return (
        <FileLinkContextMenu
          copyPath={copyPath}
          targetPath={targetPath}
          directory={isFolder}
          onOpen={null}
        >
          <span
            role="button"
            tabIndex={0}
            className={cn(
              "cursor-pointer text-muted-foreground underline decoration-dotted underline-offset-2",
              className,
            )}
            title={title ?? path}
            onClick={explain}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                explain();
              }
            }}
          >
            {children}
          </span>
        </FileLinkContextMenu>
      );
    }
    // Not verified yet (existence check still in flight, or it can't run), or
    // a folder with no Files tree to show it: plain text, with the path on hover.
    return (
      <FileLinkContextMenu
        copyPath={copyPath}
        targetPath={targetPath}
        directory={isFolder}
        onOpen={null}
      >
        <span className={className} title={title ?? path}>
          {children}
        </span>
      </FileLinkContextMenu>
    );
  }

  // Link text that spells out the linked file and position shows just its name;
  // a descriptive label, or text citing a different place, is kept as written.
  const linkText = typeof children === "string" ? children : null;
  const shortLabel =
    linkText && citesSamePlace(linkText, path, resolvedPath, root, home)
      ? shortFileCitationLabel(linkText)
      : null;

  // No href: the parked fragment would still navigate on cmd/middle-click, and
  // no URL opens the FileViewer. role/tabIndex/onKeyDown restore button semantics.
  const link = (
    <FileLinkContextMenu
      copyPath={copyPath}
      targetPath={targetPath}
      directory={isFolder}
      onOpen={openWorkspaceFile}
    >
      <a
        {...props}
        role="button"
        tabIndex={0}
        aria-label={shortLabel && linkText ? linkText : props["aria-label"]}
        title={title ?? path}
        data-streamdown="link"
        data-unverified={verified ? undefined : ""}
        // Dotted underline distinguishes "opens in the FileViewer" from a link
        // that leaves the app; the rest matches Streamdown so a file link in a
        // table cell wraps like any other.
        className={cn(STREAMDOWN_LINK_CLASS, "decoration-dotted underline-offset-2", className)}
        onClick={openWorkspaceFile}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            openWorkspaceFile();
          }
        }}
      >
        {shortLabel ?? children}
      </a>
    </FileLinkContextMenu>
  );
  if (!conversationId || isFolder || !isVideoFile(resolvedPath)) return link;
  return (
    <>
      {link}
      <MessageVideo
        conversationId={conversationId}
        path={resolvedPath}
        title={linkText ?? resolvedPath.split("/").pop() ?? resolvedPath}
        onOpenFile={openWorkspaceFile}
      />
    </>
  );
}

/** The element after a message's text that holds its video players. */
const MessageVideoRowContext = createContext<HTMLElement | null>(null);

/** Plays a linked video below the message, so the player never splits the text. */
function MessageVideo(props: VideoPlayerProps) {
  const row = useContext(MessageVideoRowContext);
  return row ? createPortal(<VideoPlayer compact className="shrink-0" {...props} />, row) : null;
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
  const looksUp = usePullRequestMethodServed(hostSession, "lookupPullRequest");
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
 * A file link's right-click menu: the shared file actions for a resolved path where a host runs
 * them, as with the tabs sidebar; otherwise it copies the path as cited.
 */
function FileLinkContextMenu({
  copyPath,
  targetPath,
  directory,
  onOpen,
  children,
}: {
  copyPath: string;
  targetPath: string | null;
  directory: boolean;
  /** Opens the file at the cited position; `null` while the link can't open it. */
  onOpen: (() => void) | null;
  children: React.ReactElement;
}) {
  const hostMounted = useFileActionHostMounted();
  if (!hostMounted || targetPath === null) {
    return <CopyPathMenu path={copyPath}>{children}</CopyPathMenu>;
  }
  return (
    <FileCommandsMenu path={targetPath} directory={directory} onOpen={onOpen}>
      {children}
    </FileCommandsMenu>
  );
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

/** Right-click menu that copies the path a file link names. */
function CopyPathMenu({ path, children }: { path: string; children: React.ReactElement }) {
  const copyPath = () =>
    void copyText(path).then(
      () => toast.success("Copied path"),
      () => toast.error("Couldn't copy the path"),
    );
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <ContextMenuContent>
        <ContextMenuItem onSelect={copyPath}>
          <CopyIcon />
          Copy path
        </ContextMenuItem>
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** The shared file actions for the file a link names. */
function FileCommandsMenu({
  path,
  directory,
  onOpen,
  children,
}: {
  path: string;
  directory: boolean;
  onOpen: (() => void) | null;
  children: React.ReactElement;
}) {
  const target = useFileCommandTarget(path, { directory });
  if (!target) return children;
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <ContextMenuContent>
        <FileLinkMenuItems target={target} onOpen={onOpen} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** Mounted only while the menu is open, so links at rest don't derive their actions. */
function FileLinkMenuItems({
  target,
  onOpen,
}: {
  target: FileCommandTarget;
  onOpen: (() => void) | null;
}) {
  // Opening from the menu keeps the link's cited line.
  const { commands, run } = useFileCommandsForTarget(target, { onOpen });
  return commands.map((command) => (
    <FileCommandMenuItem key={command.id} command={command} onRun={run} Item={ContextMenuItem} />
  ));
}

function citesSamePlace(
  text: string,
  target: string,
  resolvedTarget: string,
  root: string | null,
  home: string | null,
): boolean {
  const cited = splitFileCitation(text);
  const linked = splitFileCitation(target);
  return (
    resolveChatFilePath(cited.path, root, home)?.path === resolvedTarget &&
    (!cited.hasPosition ||
      (cited.line === linked.line &&
        cited.column === linked.column &&
        cited.endLine === linked.endLine))
  );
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
const PERSON_MENTION_ATTRIBUTE = "data-omnigent-person-mention";
const PERSON_MENTION_TITLE_PREFIX = "omnigent-person-mention:";
const NO_PERSON_MENTIONS: readonly PersonMentionForm[] = [];
const NO_ROLE_MENTIONS: readonly RoleMentionForm[] = [];
const ROLE_MENTION_ATTRIBUTE = "data-omnigent-role-mention";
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
  const { open } = useWorkspaceFileOpener(path, "link");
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
  inlineCode: WorkspacePathInlineCode,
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
 * normalized to `$$`.
 */
export function isPathologicalText(text: string): boolean {
  if (text.length > MAX_MARKDOWN_TEXT_LENGTH) return true;
  if (longestUnbrokenRun(text) <= MAX_UNBROKEN_TOKEN_LENGTH) return false;
  // Math lays out its whole source unbroken, link syntax included.
  if (text.includes("$$")) return true;
  // Reject known parser-amplification shapes before parsing.
  if ((text.match(/\]\(<?https?:\/\//gi)?.length ?? 0) > MAX_PARSED_LINK_TAILS) return true;
  if ((text.match(/[[\]*_`~<|]/g)?.length ?? 0) > MAX_PARSED_DELIMITERS) return true;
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

/** Turn trusted roster and person forms into links for non-clickable mention chips. */
function remarkPersonMentions(forms: readonly TicketMentionForm[], marker: string) {
  const orderedForms = [...forms].sort((left, right) => right.form.length - left.form.length);
  const labels = orderedForms.map((mention) => ({
    mention,
    pattern: new RegExp(`^${escapeRegExp(mention.form)}$`, "iu"),
  }));
  const pattern = new RegExp(
    `(?<![\\p{L}\\p{N}_@])@(${orderedForms
      .map(({ form }) => escapeRegExp(form))
      .join("|")})(?![\\p{L}\\p{N}_]|[.+@-]+[\\p{L}\\p{N}_])`,
    "giu",
  );
  const mentionNodes = (value: string): MarkdownTextNode[] => {
    const result: MarkdownTextNode[] = [];
    let offset = 0;
    for (const match of value.matchAll(pattern)) {
      const index = match.index;
      const form = match[1];
      const candidates = form ? labels.filter((candidate) => candidate.pattern.test(form)) : [];
      const roles = candidates.filter(({ mention }) => mention.roleId !== undefined);
      if (index === undefined || roles.length > 1) continue;
      const mention = (roles[0] ?? candidates[0])?.mention;
      if (!mention) continue;
      if (mention.roleId === null) continue;
      const { label } = mention;
      if (index > offset) result.push({ type: "text", value: value.slice(offset, index) });
      result.push({
        type: "link",
        url: "#mention",
        title: personMentionTitle(marker, String(forms.indexOf(mention))),
        children: [{ type: "text", value: `@${label}` }],
      });
      offset = index + match[0].length;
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
 * Wraps `MessageResponse` with {@link WorkspacePathInlineCode} via Streamdown's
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
 */
export function FilePathAwareMessageResponse({
  children,
  breaks = false,
  literalHtml = false,
  leadingCommand,
  isStreaming = false,
  linkPullRequestRefs = false,
  personMentions = NO_PERSON_MENTIONS,
  roleMentions = NO_ROLE_MENTIONS,
  components: componentOverrides,
  rehypePluginsAfterSanitizing,
  ...props
}: React.ComponentProps<typeof MessageResponse> & {
  breaks?: boolean;
  literalHtml?: boolean;
  linkPullRequestRefs?: boolean | PullRequestRefOptions;
  personMentions?: readonly PersonMentionForm[];
  roleMentions?: readonly RoleMentionForm[];
  leadingCommand?: string;
}) {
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
  // Off, text is never scanned for file references, so nothing new is listed or searched.
  const proseReferences = isFeatureEnabled(useServerInfo(), "chat_prose_file_references");

  // Extend (don't replace) Streamdown's defaults so remark-gfm survives. With
  // no option set we pass `undefined` so Streamdown uses its defaults unchanged.
  const remarkPlugins = useMemo(
    () =>
      breaks ||
      literalHtml ||
      linkPullRequestRefs ||
      mentionForms.length > 0 ||
      leadingCommand !== undefined
        ? [
            ...Object.values(defaultRemarkPlugins),
            // Before the leading command split: PR splitting rebuilds text nodes, which
            // would drop its `kbd` tag, and its new nodes have no source position.
            ...(linkPullRequestRefs
              ? [
                  [
                    remarkPullRequestRefs,
                    typeof linkPullRequestRefs === "object" ? linkPullRequestRefs : {},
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
            ...(literalHtml ? [remarkHtmlAsText] : []),
            ...(leadingCommand !== undefined
              ? [[remarkLeadingCommand, leadingCommand] as [typeof remarkLeadingCommand, string]]
              : []),
            ...(breaks ? [remarkBreaks] : []),
          ]
        : undefined,
    [breaks, literalHtml, linkPullRequestRefs, mentionForms, personMentionMarker, leadingCommand],
  );
  const finalRehypePlugins = useMemo(
    () => [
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
      ...(proseReferences ? [markProseFileReferences] : []),
    ],
    [mentionForms, personMentionMarker, rehypePluginsAfterSanitizing, proseReferences],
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
  // A new text is a new text block, with its own budget.
  const admitProseReference = useMemo(createProseReferenceBudget, [normalizedText]);

  // Defense-in-depth: a string child that is huge or carries a
  // giant unbroken token (e.g. a base64 data URL serialized into the text
  // stream) would lock the tab in the markdown pipeline + layout. Render it as
  // plain break-anywhere text instead. Both call sites (assistant text blocks
  // and the user bubble) flow through here, so this one guard covers both.
  // It checks the throttled text, the exact string the renderer gets, so its
  // parse runs at most once per throttle window.
  const pathological = useMemo(
    () => isString && isPathologicalText(throttledText),
    [isString, throttledText],
  );
  if (pathological) {
    return <PlainTextFallback text={children as string} className={props.className} />;
  }

  return (
    <MessageVideoRowContext.Provider value={videoRow}>
      <ProseReferenceBudgetContext.Provider value={proseReferences ? admitProseReference : null}>
        <MessageResponse
          // Streamdown's memo ignores plugin changes, so a command published after
          // the first render, or the feature turning on, needs a fresh tree.
          key={`${proseReferences}:${leadingCommand ?? ""}:${mentionForms.map((mention) => JSON.stringify(mention)).join("|")}`}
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
      </ProseReferenceBudgetContext.Provider>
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
  personMentions,
  roleMentions,
  linkPullRequestRefs,
}: {
  children: string;
  className?: string;
  components?: React.ComponentProps<typeof MessageResponse>["components"];
  allowWorkspaceImages?: boolean;
  personMentions?: readonly PersonMentionForm[];
  roleMentions?: readonly RoleMentionForm[];
  linkPullRequestRefs?: boolean | PullRequestRefOptions;
}) {
  return (
    <FilePathAwareMessageResponse
      mode="static"
      breaks
      literalHtml
      components={components}
      allowWorkspaceImages={allowWorkspaceImages}
      personMentions={personMentions}
      roleMentions={roleMentions}
      linkPullRequestRefs={linkPullRequestRefs}
      className={cn(PROSE_MARKDOWN_CLASS, className)}
    >
      {children}
    </FilePathAwareMessageResponse>
  );
}
