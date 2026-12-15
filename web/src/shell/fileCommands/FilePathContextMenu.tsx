import { useState, type MouseEvent, type ReactElement } from "react";
import { CopyIcon } from "lucide-react";
import { toast } from "sonner";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { copyText } from "@/lib/clipboard";
import { absoluteWorkspacePath } from "@/lib/composerContext";
import { resolveChatFilePath } from "@/hooks/useWorkspaceChangedFiles";
import { splitWorkspaceFileCitation } from "@/components/ai-elements/streamdown-security";
import { useFileViewer, useWorkspacePaths } from "../FileViewerContext";
import { useRebasePath } from "@/lib/routing";
import {
  DropdownMenuAtPoint,
  DropdownMenuContent,
  DropdownMenuItem,
} from "@/components/ui/dropdown-menu";
import { outputFilePathAtOffset } from "./outputFilePath";
import { FileCommandMenuItem } from "./FileCommandMenuItem";
import { type FileCommandTarget, useFileCommandTarget } from "./target";
import { requestFileAction, useFileActionHostMounted } from "./fileActionStore";
import { fileCommands, type FileCommandId } from "./model";
import { fileCommandFacts, useFileCommandEnvironment } from "./useFileCommandFacts";
import { runFileAction } from "./runFileAction";

/** A path menu for plain chat text and tool output, resolved only on right-click. */
export function useOutputFilePathMenu() {
  const { root, home } = useWorkspacePaths();
  const openFile = useFileViewer();
  const [selected, setSelected] = useState<{ path: string; x: number; y: number } | null>(null);
  const onContextMenu = (event: MouseEvent<HTMLElement>) => {
    if (event.defaultPrevented || !(event.target instanceof Element)) return;
    if (event.target.closest("a, button, input, textarea, [contenteditable=true], [role=menu]"))
      return;
    const document = event.target.ownerDocument as Document & {
      caretPositionFromPoint?: (
        x: number,
        y: number,
      ) => { offsetNode: Node; offset: number } | null;
      caretRangeFromPoint?: (x: number, y: number) => Range | null;
    };
    const position = document.caretPositionFromPoint?.(event.clientX, event.clientY);
    const caret = position ? null : document.caretRangeFromPoint?.(event.clientX, event.clientY);
    const node = position?.offsetNode ?? caret?.startContainer;
    const offset = position?.offset ?? caret?.startOffset;
    if (
      !node ||
      node.nodeType !== Node.TEXT_NODE ||
      offset === undefined ||
      !event.target.contains(node)
    )
      return;
    const hit = document.createRange();
    hit.setStart(node, Math.max(0, offset - 1));
    hit.setEnd(node, Math.min(node.textContent?.length ?? 0, offset + 1));
    const onText = Array.from(hit.getClientRects()).some(
      (rect) =>
        event.clientX >= rect.left &&
        event.clientX <= rect.right &&
        event.clientY >= rect.top &&
        event.clientY <= rect.bottom,
    );
    if (!onText) return;
    // Code panels render lines as block spans without newline text between them.
    const container =
      event.target.closest("[data-code-highlighted] pre > code > span, pre, p, li, td, dd") ??
      event.target;
    const range = document.createRange();
    range.selectNodeContents(container);
    range.setEnd(node, offset);
    const path = outputFilePathAtOffset(container.textContent ?? "", range.toString().length);
    if (!path) return;
    event.preventDefault();
    event.stopPropagation();
    setSelected({ path, x: event.clientX, y: event.clientY });
  };
  const citation = selected ? splitWorkspaceFileCitation(selected.path) : null;
  const citedPath = citation?.path ?? "";
  const targetPath = selected ? (resolveChatFilePath(citedPath, root, home)?.path ?? null) : null;
  const copyPath =
    targetPath === null ? citedPath : (absoluteWorkspacePath(targetPath, root) ?? targetPath);
  const onOpen =
    openFile && targetPath
      ? () => {
          if (citation?.line == null) openFile(targetPath);
          else
            openFile(targetPath, {
              line: citation.line,
              ...(citation.column ? { column: citation.column } : {}),
              ...(citation.endLine ? { endLine: citation.endLine } : {}),
            });
        }
      : null;
  const menu = selected && (
    <DropdownMenuAtPoint point={selected} onClose={() => setSelected(null)}>
      <DropdownMenuContent onClick={(event) => event.stopPropagation()}>
        <OutputPathMenuItems path={targetPath} copyPath={copyPath} onOpen={onOpen} />
      </DropdownMenuContent>
    </DropdownMenuAtPoint>
  );
  return { onContextMenu, menu };
}

/** Mounted only for the path under the pointer, so output at rest derives no file actions. */
function OutputPathMenuItems({
  path,
  copyPath,
  onOpen,
}: {
  path: string | null;
  copyPath: string;
  onOpen: (() => void) | null;
}) {
  const target = useFileCommandTarget(path);
  return target ? (
    <FileLinkMenuItems target={target} onOpen={onOpen} Item={DropdownMenuItem} />
  ) : (
    <CopyPathItem path={copyPath} Item={DropdownMenuItem} />
  );
}

/**
 * A file link's right-click menu uses the shared file actions for a resolved path.
 * A path the resolver rejects can still be copied as cited.
 */
export function FilePathContextMenu({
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
  children: ReactElement;
}) {
  if (targetPath === null) {
    return <CopyPathMenu path={copyPath}>{children}</CopyPathMenu>;
  }
  return (
    <FileCommandsMenu path={targetPath} directory={directory} onOpen={onOpen}>
      {children}
    </FileCommandsMenu>
  );
}

/** Right-click menu that copies the path a file link names. */
function CopyPathMenu({ path, children }: { path: string; children: ReactElement }) {
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <ContextMenuContent onClick={(event) => event.stopPropagation()}>
        <CopyPathItem path={path} Item={ContextMenuItem} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

function CopyPathItem({
  path,
  Item,
}: {
  path: string;
  Item: typeof ContextMenuItem | typeof DropdownMenuItem;
}) {
  return (
    <Item
      onSelect={() =>
        void copyText(path).then(
          () => toast.success("Copied path"),
          () => toast.error("Couldn't copy the path"),
        )
      }
    >
      <CopyIcon />
      Copy path
    </Item>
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
  children: ReactElement;
}) {
  const target = useFileCommandTarget(path, { directory });
  if (!target) return children;
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <ContextMenuContent onClick={(event) => event.stopPropagation()}>
        <FileLinkMenuItems target={target} onOpen={onOpen} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** Mounted only while the menu is open, so links at rest don't derive their actions. */
function FileLinkMenuItems({
  target,
  onOpen,
  Item = ContextMenuItem,
}: {
  target: FileCommandTarget;
  onOpen: (() => void) | null;
  Item?: typeof ContextMenuItem | typeof DropdownMenuItem;
}) {
  const hostMounted = useFileActionHostMounted();
  const rebasePath = useRebasePath();
  const environment = useFileCommandEnvironment(target.hostId, target.conversationId);
  const commands = fileCommands(
    fileCommandFacts(target, environment, { openable: onOpen !== null }),
  );
  const run = (id: FileCommandId) => {
    if (id === "open") onOpen?.();
    else if (
      id !== "open-in-new-tab" &&
      id !== "open-as-root" &&
      id !== "open-on-code-host" &&
      id !== "copy-previous-path"
    ) {
      if (hostMounted) requestFileAction(target, id);
      else runFileAction({ target, command: id, linkState: "" }, environment, rebasePath);
    }
  };
  return commands.map((command) => (
    <FileCommandMenuItem key={command.id} command={command} onRun={run} Item={Item} />
  ));
}
