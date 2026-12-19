// Renders file and folder references in chat markdown as links that open the
// FileViewer, or the Files tree for a folder.

import type React from "react";
import { useMemo } from "react";
import { CopyIcon } from "lucide-react";
import { FileCommandMenuItem } from "@/shell/fileCommands/FileCommandMenuItem";
import { type FileCommandTarget, useFileCommandTarget } from "@/shell/fileCommands/target";
import { useFileCommandsForTarget } from "@/shell/fileCommands/useFileCommands";
import { useFileActionHostMounted } from "@/shell/fileCommands/fileActionStore";
import { toast } from "sonner";
import {
  INLINE_CODE_LINE_NOTE_ATTR,
  PROSE_FILE_REFERENCE_ENDS_ATTR,
} from "@/components/ai-elements/streamdown-security";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { showToast } from "@/components/ui/toast";
import {
  resolveReferenceCandidate,
  type ResolvedFileReference,
  useFileReference,
} from "@/hooks/useFileReference";
import { looksLikeWorkspaceFilePath } from "@/hooks/useWorkspaceChangedFiles";
import { copyText } from "@/lib/clipboard";
import {
  findProseFileReferences,
  mergeProseExtents,
  parseFileReference,
  shortFileCitationLabel,
  splitFileCitation,
} from "@/lib/fileReferences";
import { cn } from "@/lib/utils";
import { MessageVideo } from "./MessageVideo";
import { isVideoFile } from "@/lib/video";
import { useFileViewerConversationId, useWorkspacePaths } from "@/shell/FileViewerContext";

// Streamdown hands each component override the source hast node alongside the
// element's own props; spread onto a DOM element it renders node="[object Object]".
export type WithHastNode<T> = T & { node?: unknown };

// Streamdown's own anchor styling. index.css keys the pointer cursor and the
// table-cell `overflow-wrap` rule on the `data-streamdown="link"` attribute.
export const STREAMDOWN_LINK_CLASS = "wrap-anywhere font-medium text-link underline";
// A dotted underline marks "opens in the app" apart from a link that leaves it.
const FILE_LINK_CLASS = cn(STREAMDOWN_LINK_CLASS, "decoration-dotted underline-offset-2");

/** Keyboard activation for a non-button element given `role="button"`. */
function activateOnKey(action: () => void) {
  return (event: React.KeyboardEvent) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      action();
    }
  };
}

function lineNotePosition(note: unknown): { line: number; endLine?: number } | null {
  if (typeof note !== "string") return null;
  const [line, endLine] = note.split("-").map(Number);
  if (!Number.isSafeInteger(line) || line <= 0) return null;
  return { line, ...(Number.isSafeInteger(endLine) && endLine > line ? { endLine } : {}) };
}

/**
 * Inline `code` that names an existing file or folder renders as a link; any
 * other span (`git status`, `useState`, a missing path) stays styled code.
 * A link shows the file name and position; the full text stays its accessible
 * name and hover title.
 */
export function InlineCodeFileReference({
  children,
  className,
  node: _node,
  [INLINE_CODE_LINE_NOTE_ATTR]: lineNote,
  ...codeProps
}: WithHastNode<React.ComponentPropsWithoutRef<"code">> & {
  [INLINE_CODE_LINE_NOTE_ATTR]?: string;
}) {
  const text = typeof children === "string" ? children : "";
  const reference = useMemo(() => parseFileReference(text, "code"), [text]);
  const position = useMemo(
    () => (reference?.citation.hasPosition ? null : lineNotePosition(lineNote)),
    [reference, lineNote],
  );
  const cited = reference?.citation.path ?? "";
  const { open } = useFileReference(reference, {
    position,
    openWhileAsleep: looksLikeWorkspaceFilePath(cited) || isVideoFile(cited) || /^[~/]/.test(cited),
  });

  if (open) {
    const shortLabel = shortFileCitationLabel(text);
    // An inline <code>, not a <button>: a button is an atomic inline-block,
    // so a long path couldn't wrap across lines.
    return (
      <code
        role="button"
        tabIndex={0}
        data-streamdown="inline-code"
        className={cn(
          "font-mono text-ui text-link underline decoration-dotted underline-offset-2 transition-colors cursor-pointer",
          className,
        )}
        aria-label={shortLabel ? text : undefined}
        title={shortLabel ? text : undefined}
        onClick={open}
        onKeyDown={activateOnKey(open)}
        {...codeProps}
      >
        {shortLabel ?? children}
      </code>
    );
  }
  // Streamdown's default inline-code styling, so non-path code looks unchanged.
  return (
    <code
      className={cn("rounded bg-muted px-1.5 py-0.5 font-mono text-ui", className)}
      data-streamdown="inline-code"
      {...codeProps}
    >
      {children}
    </code>
  );
}

/**
 * A path found in plain prose. It links once a check finds the file; until
 * then, and when nothing is there, it is the text as written. A path that may
 * run on through spaces links the longest stretch that names a real file.
 */
export function ProseFileReference({
  children,
  node: _node,
  [PROSE_FILE_REFERENCE_ENDS_ATTR]: ends,
}: WithHastNode<{ children?: React.ReactNode }> & { [PROSE_FILE_REFERENCE_ENDS_ATTR]?: string }) {
  const text = typeof children === "string" ? children : "";
  const merged = useMemo(() => {
    const lengths = (ends ?? String(text.length)).split(",").map(Number);
    return mergeProseExtents(text, lengths);
  }, [text, ends]);
  const reference = merged?.reference ?? null;
  const resolved = useFileReference(reference, {
    // Searching for a bare prose word is too noisy; a directory or position is evidence.
    search:
      !!reference &&
      new Set(merged?.candidateLengths).size === 1 &&
      (reference.hasDirectory || reference.citation.hasPosition),
  });
  if (!merged) return children;
  // While a longer extent may still win, the tail can't be read on its own yet.
  if (!resolved.open && resolved.status === "pending") return children;
  // Unlinked, only the shortest extent is spent; the rest may hold other references.
  const length = resolved.open
    ? resolved.candidateIndex >= 0
      ? merged.candidateLengths[resolved.candidateIndex]
      : text.length
    : Math.min(...merged.candidateLengths);
  const linked = text.slice(0, length);
  const tail = <ProseText text={text.slice(length)} />;
  if (!resolved.open) {
    return (
      <>
        {linked}
        {tail}
      </>
    );
  }
  return (
    <>
      <FileLinkContextMenu
        copyPath={resolved.copyPath}
        targetPath={resolved.path || null}
        directory={resolved.status === "folder"}
        onOpen={resolved.open}
      >
        <a
          role="button"
          tabIndex={0}
          data-streamdown="link"
          className={FILE_LINK_CLASS}
          title={resolved.path}
          onClick={resolved.open}
          onKeyDown={activateOnKey(resolved.open)}
        >
          {linked}
        </a>
      </FileLinkContextMenu>
      {tail}
    </>
  );
}

/** Prose left over after a reference, scanned again for references of its own. */
function ProseText({ text }: { text: string }) {
  const references = useMemo(() => findProseFileReferences(text), [text]);
  const parts: React.ReactNode[] = [];
  let cursor = 0;
  for (const reference of references) {
    const end = reference.extents[0].end;
    parts.push(
      text.slice(cursor, reference.start),
      <ProseFileReference
        key={reference.start}
        {...{
          [PROSE_FILE_REFERENCE_ENDS_ATTR]: reference.extents
            .map((extent) => extent.end - reference.start)
            .join(","),
        }}
      >
        {text.slice(reference.start, end)}
      </ProseFileReference>,
    );
    cursor = end;
  }
  parts.push(text.slice(cursor));
  return parts;
}

/**
 * A markdown link whose target is a local path (moved onto a data attribute by
 * `markWorkspaceFileLinks`, its href parked on an inert fragment). It opens the
 * FileViewer or the Files tree, plays a video, or, when the path names nothing,
 * stays text: with feedback on activation once the path is known to be dead.
 * Every form offers "Copy path" on right-click, since there is no href to copy.
 */
export function MarkdownFileLink({
  path,
  children,
  className,
  title,
  ...props
}: Omit<React.ComponentPropsWithoutRef<"a">, "href"> & { path: string }) {
  const reference = useMemo(() => parseFileReference(path, "link"), [path]);
  const resolved = useFileReference(reference, { openWhileAsleep: true });
  // A destination the parser rejects (`/`, `..`) is still copied as written.
  const copyPath = resolved.copyPath || path;
  // File actions need a path the resolver accepted; anything else only copies the text.
  const targetPath = resolved.path || null;
  const conversationId = useFileViewerConversationId();
  const { root, home } = useWorkspacePaths();

  if (!resolved.open) {
    if (resolved.status === "missing" || resolved.status === "invalid") {
      const explain = () =>
        showToast(
          resolved.status === "missing" && resolved.path
            ? `Can't open ${resolved.path}: it wasn't found in this session's reachable filesystem.`
            : `Can't open ${path}: it doesn't resolve to an openable file path.`,
        );
      return (
        <FileLinkContextMenu
          copyPath={copyPath}
          targetPath={targetPath}
          directory={false}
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
            onKeyDown={activateOnKey(explain)}
          >
            {children}
          </span>
        </FileLinkContextMenu>
      );
    }
    // Not verified yet, or a folder with no Files tree to show it.
    return (
      <FileLinkContextMenu
        copyPath={copyPath}
        targetPath={targetPath}
        directory={resolved.status === "folder"}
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
    linkText && citesSamePlace(linkText, path, resolved, root, home)
      ? shortFileCitationLabel(linkText)
      : null;

  const link = (
    <FileLinkContextMenu
      copyPath={copyPath}
      targetPath={targetPath}
      directory={resolved.status === "folder"}
      onOpen={resolved.open}
    >
      <a
        {...props}
        role="button"
        tabIndex={0}
        aria-label={shortLabel && linkText ? linkText : props["aria-label"]}
        title={title ?? path}
        data-streamdown="link"
        className={cn(FILE_LINK_CLASS, className)}
        onClick={resolved.open}
        onKeyDown={activateOnKey(resolved.open)}
      >
        {shortLabel ?? children}
      </a>
    </FileLinkContextMenu>
  );
  if (!conversationId || resolved.status !== "file" || !isVideoFile(resolved.path)) return link;
  return (
    <>
      {link}
      <MessageVideo
        conversationId={conversationId}
        path={resolved.path}
        title={linkText ?? resolved.path.split("/").pop() ?? resolved.path}
        onOpenFile={resolved.open}
      />
    </>
  );
}

/** Whether link text names the same file and position the link opens. */
function citesSamePlace(
  text: string,
  target: string,
  resolved: ResolvedFileReference,
  root: string | null,
  home: string | null,
): boolean {
  const cited = splitFileCitation(text);
  const linked = splitFileCitation(target);
  const citedPath = resolveReferenceCandidate(cited.path.replace(/^(\.\/)+/, ""), root, home);
  return (
    !!citedPath &&
    citedPath !== "pending" &&
    citedPath.path === resolved.path &&
    (!cited.hasPosition ||
      (cited.line === linked.line &&
        cited.column === linked.column &&
        cited.endLine === linked.endLine))
  );
}

/** Opens a tagged file or folder from a sent message's mention pill. */
export function useMentionedFile(path: string): (() => void) | null {
  const reference = useMemo(() => parseFileReference(path, "link"), [path]);
  return useFileReference(reference, { openWhileAsleep: true }).open;
}

/** Right-click menu for a file link: the shared file actions, or Copy path without them. */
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
