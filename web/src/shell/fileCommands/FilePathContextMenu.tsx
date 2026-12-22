import { useState, useSyncExternalStore, type MouseEvent, type ReactElement } from "react";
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
import { useWorkspacePaths } from "../FileViewerContext";
import {
  DropdownMenuAtPoint,
  DropdownMenuContent,
  DropdownMenuItem,
} from "@/components/ui/dropdown-menu";
import { outputFilePathAtOffset } from "./outputFilePath";
import { FileCommandMenuItem } from "./FileCommandMenuItem";
import { useFileActionHostMounted } from "./fileActionStore";
import { type FileCommandTarget, useFileCommandTarget } from "./target";
import { useFileCommandsForTarget } from "./useFileCommands";

function hasTextSelection(selection: Selection | null): boolean {
  return selection !== null && !selection.isCollapsed && selection.toString().trim() !== "";
}

// One document listener serves every path menu; each re-renders only when the answer flips.
function subscribeToSelection(onChange: () => void) {
  document.addEventListener("selectionchange", onChange);
  return () => document.removeEventListener("selectionchange", onChange);
}

/** Whether text is selected anywhere in the page, so a right-click should copy the selection. */
function useTextSelected(): boolean {
  return useSyncExternalStore(
    subscribeToSelection,
    () => hasTextSelection(document.getSelection()),
    () => false,
  );
}

/** A path menu for plain chat text and tool output, resolved only on right-click. */
export function useOutputFilePathMenu() {
  const { root, home } = useWorkspacePaths();
  const [selected, setSelected] = useState<{ path: string; x: number; y: number } | null>(null);
  const onContextMenu = (event: MouseEvent<HTMLElement>) => {
    if (event.defaultPrevented || !(event.target instanceof Element)) return;
    // A selection keeps the native menu, so Copy copies what was selected.
    if (hasTextSelection(event.target.ownerDocument.getSelection())) return;
    if (
      event.target.closest(
        "a, button, input, textarea, [contenteditable=true], [role=menu], [data-streamdown=inline-code]",
      )
    )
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
  const menu = selected && (
    <DropdownMenuAtPoint point={selected} onClose={() => setSelected(null)}>
      <DropdownMenuContent onClick={(event) => event.stopPropagation()}>
        <CopyPathItem path={copyPath} Item={DropdownMenuItem} />
      </DropdownMenuContent>
    </DropdownMenuAtPoint>
  );
  return { onContextMenu, menu };
}

/** Right-click menu that copies the path a chat reference names. */
export function FilePathContextMenu({
  copyPath,
  children,
}: {
  copyPath: string;
  children: ReactElement;
}) {
  // While text is selected the trigger stands down, so the native menu copies the selection.
  const textSelected = useTextSelected();
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild disabled={textSelected}>
        {children}
      </ContextMenuTrigger>
      <ContextMenuContent onClick={(event) => event.stopPropagation()}>
        <CopyPathItem path={copyPath} Item={ContextMenuItem} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** Markdown file links, outside-workspace ones included, use shared actions where a host runs. */
export function WorkspaceFileLinkContextMenu({
  copyPath,
  path,
  directory,
  onOpen,
  children,
}: {
  copyPath: string;
  path: string | null;
  directory: boolean;
  onOpen: (() => void) | null;
  children: ReactElement;
}) {
  const hostMounted = useFileActionHostMounted();
  const target = useFileCommandTarget(path, { directory });
  if (!hostMounted || !target) {
    return <FilePathContextMenu copyPath={copyPath}>{children}</FilePathContextMenu>;
  }
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <ContextMenuContent onClick={(event) => event.stopPropagation()}>
        <WorkspaceFileLinkMenuItems target={target} onOpen={onOpen} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** Derive shared file actions only while the markdown link's menu is open. */
function WorkspaceFileLinkMenuItems({
  target,
  onOpen,
}: {
  target: FileCommandTarget;
  onOpen: (() => void) | null;
}) {
  const { commands, run } = useFileCommandsForTarget(target, { onOpen });
  return commands.map((command) => (
    <FileCommandMenuItem key={command.id} command={command} onRun={run} Item={ContextMenuItem} />
  ));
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
