import { CornerLeftUpIcon, FolderDotIcon } from "lucide-react";
import { useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import type { WorkspaceReach } from "@/hooks/useWorkspaceChangedFiles";
import { OUTSIDE_REACH_REASON } from "./fileTree/treeRoot";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";

export const AT_TOP_FOLDER_REASON = "Already at the top folder.";
export const HOSTLESS_REASON = "Only a session with a host can browse outside its workspace.";
export const SANDBOXED_REASON = "This session’s sandbox keeps it inside its workspace.";
export const WORKSPACE_ONLY_REASON = "This session can only browse inside its workspace.";

interface BrowseLocationBarProps {
  /** Absolute path currently shown. */
  current: string;
  /** Absolute workspace root, so the picker can offer a one-click return. */
  workspace: string;
  /** Host whose filesystem the picker browses, or null when not host-bound. */
  hostId: string | null;
  /**
   * Whether THIS viewer may browse outside the workspace. Distinct from
   * {@link reach}, which describes what the *environment* can reach and is
   * identical for every viewer of a session — a collaborator who is not the
   * owner is refused (403) however wide the environment's own reach is.
   */
  canBrowseOutside: boolean;
  /** The session's reported reach, or null while the metadata loads. */
  reach: WorkspaceReach | null;
  /** Navigate to an absolute path. */
  onNavigate: (absolutePath: string) => void;
  /** Message shown under the path when the last navigation was refused. */
  error?: string | null;
}

/**
 * Working-folder path in the files header, clickable to browse elsewhere.
 *
 * The path opens the same directory browser the new-session flow uses to pick
 * a workspace, so choosing where to look is one interaction the user has
 * already learned — and it brings that browser's typed path, Up / Home, and
 * show-hidden along with it. Navigation remains provisional until Confirm,
 * matching every other workspace-browser invocation.
 *
 * Falls back to a plain path label when the full browser is unavailable. The
 * parent button remains enabled only while moving upward stays inside the
 * workspace, avoiding an owner-scoped host browse that would be refused; its
 * tooltip otherwise says why it can't go up.
 *
 * @param current Absolute path currently shown.
 * @param workspace Absolute workspace root, for the picker's return button.
 * @param hostId Host whose filesystem to browse.
 * @param canBrowseOutside Whether this viewer is allowed to leave the workspace.
 * @param reach The session's reported reach, or null while loading.
 * @param onNavigate Fired with the absolute path to browse to.
 * @param error Message to show when the last navigation was refused.
 */
export function BrowseLocationBar({
  current,
  workspace,
  hostId,
  canBrowseOutside,
  reach,
  onNavigate,
  error,
}: BrowseLocationBarProps) {
  const [open, setOpen] = useState(false);
  const {
    canRoam,
    parent: navigableParent,
    parentUnavailableReason,
  } = browseNavigation({
    current,
    workspace,
    hostId,
    canBrowseOutside,
    reach,
  });

  if (!canRoam) {
    return (
      <TooltipProvider>
        <span className="flex min-w-0 flex-1 items-center gap-[2px]">
          <ParentFolderButton
            parent={navigableParent}
            unavailableReason={parentUnavailableReason}
            onNavigate={onNavigate}
          />
          <WorkspaceRootButton current={current} workspace={workspace} onNavigate={onNavigate} />
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="inline-block min-w-0 flex-1 truncate font-medium text-ui">
                {basename(current)}
              </span>
            </TooltipTrigger>
            <TooltipContent side="bottom">{current}</TooltipContent>
          </Tooltip>
        </span>
      </TooltipProvider>
    );
  }

  return (
    <span className="flex min-w-0 flex-1 flex-col">
      <span className="flex min-w-0 items-center gap-[2px]">
        <ParentFolderButton
          parent={navigableParent}
          unavailableReason={parentUnavailableReason}
          onNavigate={onNavigate}
        />
        <WorkspaceRootButton current={current} workspace={workspace} onNavigate={onNavigate} />
        <button
          type="button"
          title={open ? undefined : current}
          aria-label={`Working folder: ${current}. Click to browse.`}
          aria-expanded={open}
          onClick={() => setOpen(true)}
          className="min-w-0 flex-1 cursor-pointer rounded px-1 py-0.5 text-left hover:bg-muted hover:text-foreground"
          data-testid="browse-location-path"
        >
          <PathText path={current} />
        </button>
      </span>
      <WorkspacePickerDialog
        open={open}
        onOpenChange={setOpen}
        hostId={hostId}
        initialPath={current}
        workspacePath={workspace}
        onConfirm={onNavigate}
      />
      {error && (
        <span className="truncate text-[10px] text-destructive" data-testid="browse-location-error">
          {error}
        </span>
      )}
    </span>
  );
}

function WorkspaceRootButton({
  current,
  workspace,
  onNavigate,
}: {
  current: string;
  workspace: string;
  onNavigate: (absolutePath: string) => void;
}) {
  if (current === workspace) return null;

  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Back to working folder"
            className="shrink-0 text-muted-foreground hover:text-foreground"
            onClick={() => onNavigate(workspace)}
          >
            <FolderDotIcon />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">Back to working folder</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

function ParentFolderButton({
  parent,
  unavailableReason,
  onNavigate,
}: {
  parent: string | null;
  unavailableReason: string | null;
  onNavigate: (absolutePath: string) => void;
}) {
  const buttonRef = useRef<HTMLButtonElement>(null);
  // Pressing or clicking the button closes its tooltip unless prevented, which would hide the reason.
  const keepReasonOpen = (event: { preventDefault: () => void }) => {
    if (parent === null) event.preventDefault();
  };
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          {/* aria-disabled, not disabled, so the tooltip can still say why. */}
          <Button
            ref={buttonRef}
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Go to parent folder"
            aria-disabled={parent === null || undefined}
            className="shrink-0 text-muted-foreground hover:text-foreground aria-disabled:cursor-default aria-disabled:opacity-50 aria-disabled:hover:bg-transparent aria-disabled:hover:text-muted-foreground"
            onPointerDown={keepReasonOpen}
            onClick={(event) => {
              if (parent) onNavigate(parent);
              else keepReasonOpen(event);
            }}
          >
            <CornerLeftUpIcon />
          </Button>
        </TooltipTrigger>
        <TooltipContent
          side="bottom"
          onPointerDownOutside={(event) => {
            if (buttonRef.current?.contains(event.target as Node)) keepReasonOpen(event);
          }}
        >
          {unavailableReason ?? "Back one folder"}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/** A path as `/`-separated, without a trailing `/`, so two spellings of one folder compare equal. */
const normalizePath = (value: string) => value.replaceAll("\\", "/").replace(/\/+$/, "");

/**
 * Where the files header can step from ``current``: its parent, while moving up stays
 * inside the workspace or this viewer may roam the host, and back to the workspace root.
 * When ``parent`` is null, ``parentUnavailableReason`` says why.
 */
export function browseNavigation({
  current,
  workspace,
  hostId,
  canBrowseOutside,
  reach,
}: Pick<
  BrowseLocationBarProps,
  "current" | "workspace" | "hostId" | "canBrowseOutside" | "reach"
>): {
  canRoam: boolean;
  parent: string | null;
  parentUnavailableReason: string | null;
  workspaceRoot: string | null;
} {
  const canRoam = canBrowseOutside && (reach?.unconfined ?? false) && hostId !== null;
  const parent = parentPath(current);
  const navigable = parent !== null && (canRoam || pathIsWithin(parent, workspace));
  return {
    canRoam,
    parent: navigable ? parent : null,
    parentUnavailableReason: navigable
      ? null
      : blockedParentReason(parent, { hostId, canBrowseOutside, reach }),
    // "/repo/" and "C:\repo" name the same folder as "/repo" and "C:/repo".
    workspaceRoot: normalizePath(current) === normalizePath(workspace) ? null : workspace,
  };
}

/** Why the header can't step up: there's no parent, or this viewer can't leave the workspace. */
function blockedParentReason(
  parent: string | null,
  {
    hostId,
    canBrowseOutside,
    reach,
  }: Pick<BrowseLocationBarProps, "hostId" | "canBrowseOutside" | "reach">,
): string {
  if (parent === null) return AT_TOP_FOLDER_REASON;
  if (!canBrowseOutside) return OUTSIDE_REACH_REASON;
  if (hostId === null) return HOSTLESS_REASON;
  return reach?.unconfined === false ? SANDBOXED_REASON : WORKSPACE_ONLY_REASON;
}

/**
 * Render an absolute path, truncating the *start* when it doesn't fit.
 *
 * A path's tail is the informative part — which folder you are in — so the
 * usual end-ellipsis would hide exactly what the user needs to read. The RTL
 * container moves the ellipsis to the front; the inner ``bdi`` keeps the path
 * itself reading left-to-right so the leading slash stays where it belongs.
 *
 * @param path Absolute path to display.
 */
function PathText({ path }: { path: string }) {
  return (
    <span dir="rtl" className="block truncate text-left font-medium text-ui">
      <bdi dir="ltr">{path}</bdi>
    </span>
  );
}

/**
 * Last path segment, or "/" for the filesystem root.
 *
 * Splits on both separators: a Windows host reports its workspace with
 * backslashes, and those sessions still need a readable folder name.
 */
function basename(absolutePath: string): string {
  if (absolutePath === "/" || absolutePath === "") return "/";
  return absolutePath.split(/[/\\]/).filter(Boolean).pop() ?? absolutePath;
}

function parentPath(absolutePath: string): string | null {
  const usesBackslashes = absolutePath.includes("\\");
  const normalized = absolutePath.replaceAll("\\", "/").replace(/\/+$/, "");
  if (normalized === "" || normalized === "/" || /^[A-Za-z]:$/.test(normalized)) return null;

  const separator = normalized.lastIndexOf("/");
  if (separator < 0) return null;
  let parent = separator === 0 ? "/" : normalized.slice(0, separator);
  if (/^[A-Za-z]:$/.test(parent)) parent += "/";
  return usesBackslashes ? parent.replaceAll("/", "\\") : parent;
}

function pathIsWithin(path: string, root: string): boolean {
  const normalizedPath = normalizePath(path);
  const normalizedRoot = normalizePath(root);
  return normalizedPath === normalizedRoot || normalizedPath.startsWith(`${normalizedRoot}/`);
}
