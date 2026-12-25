import {
  useEffect,
  useState,
  useSyncExternalStore,
  type MouseEvent,
  type ReactElement,
} from "react";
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
import { useChatLinkWorkspacePaths } from "../FileViewerContext";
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

// Read at the press, before macOS selects the word under a right-click, so only a selection
// the reader made keeps the native menu. One capture listener serves every path menu.
let selectedAtPress = false;
const pressListeners = new Set<() => void>();
function recordPress() {
  const selected = hasTextSelection(document.getSelection());
  if (selected === selectedAtPress) return;
  selectedAtPress = selected;
  for (const listener of pressListeners) listener();
}
function subscribeToPress(onChange: () => void) {
  if (pressListeners.size === 0) document.addEventListener("pointerdown", recordPress, true);
  pressListeners.add(onChange);
  return () => {
    pressListeners.delete(onChange);
    if (pressListeners.size === 0) document.removeEventListener("pointerdown", recordPress, true);
  };
}

// The path menu took this right-click, so a word the browser selected for it isn't the reader's.
function clearRightClickSelection() {
  document.getSelection()?.removeAllRanges();
}

/** Whether text was selected when the pointer last went down, so the native menu should copy it. */
function useTextSelectedAtPress(): boolean {
  return useSyncExternalStore(
    subscribeToPress,
    () => selectedAtPress,
    () => false,
  );
}

/** The container's text up to `end`, or all of it, reading each `<br>` as a line break. */
function textWithLineBreaks(container: Node, end?: { node: Node; offset: number }): string {
  const walker = container.ownerDocument!.createTreeWalker(
    container,
    NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT,
  );
  let text = "";
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.nodeType === Node.TEXT_NODE) {
      const value = node.textContent ?? "";
      if (node === end?.node) return text + value.slice(0, end.offset);
      text += value;
    } else if (node.nodeName === "BR") {
      text += "\n";
    }
  }
  return text;
}

/** A path menu for plain chat text and tool output, resolved only on right-click. */
export function useOutputFilePathMenu() {
  // The pending root counts, as for chat links, so a cold load still copies host-absolute.
  const { root, home } = useChatLinkWorkspacePaths();
  const [selected, setSelected] = useState<{ path: string; x: number; y: number } | null>(null);
  // Records each press without re-rendering this container; the handler reads it as the menu opens.
  useEffect(() => subscribeToPress(() => {}), []);
  const onContextMenu = (event: MouseEvent<HTMLElement>) => {
    if (event.defaultPrevented || !(event.target instanceof Element)) return;
    // A selection keeps the native menu, so Copy copies what was selected.
    if (selectedAtPress) return;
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
    // User messages separate an HTML block's lines with `<br>` alone, so read it as a break.
    const path = outputFilePathAtOffset(
      textWithLineBreaks(container),
      textWithLineBreaks(container, { node, offset }).length,
    );
    if (!path) return;
    event.preventDefault();
    event.stopPropagation();
    clearRightClickSelection();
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
  const textSelected = useTextSelectedAtPress();
  return (
    <ContextMenu onOpenChange={(open) => open && clearRightClickSelection()}>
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
