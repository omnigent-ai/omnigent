// Copy-path button for workspace file rows and the files header.
//
// Two presentations from one component: rows pass `revealOnHover` so the icon
// is hidden until the parent row (which must carry the Tailwind `group` class)
// is hovered, matching FileDownloadButton; the header omits it so the icon is
// always visible next to the hidden-files eye. Tooltip rendering relies on a
// `TooltipProvider` ancestor — callers must ensure one exists.

import { CheckIcon, CopyIcon } from "lucide-react";
import { useContext, useEffect, useRef, useState } from "react";
import { joinBrowseLocation } from "@/hooks/useWorkspaceChangedFiles";
import { copyText } from "@/lib/clipboard";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { COPY_PATH_LABELS } from "./fileCommands/model";
import { type CopyPathCommandId, pathToCopy, useFileCommandTarget } from "./fileCommands/target";
import { RevealBaseContext } from "./RevealInFileManager";

interface CopyPathButtonProps {
  /** Path to place on the clipboard, e.g. ``"src/main.py"``. */
  path: string;
  /**
   * The file menu's copy action to perform, which then names the tooltip; without it the
   * button copies `path` as given.
   */
  command?: CopyPathCommandId;
  /** Tooltip text at rest, e.g. ``"Copy path"``. */
  label?: string;
  /**
   * Hide the icon until the parent row is hovered. The parent must carry the
   * Tailwind ``group`` class. Omit for always-visible placements (the header).
   */
  revealOnHover?: boolean;
}

/**
 * A small copy icon button that puts *path* on the clipboard.
 *
 * Feedback is transient and in place: the icon becomes a check for two
 * seconds on success, or turns red with a "Copy failed" tooltip for three.
 * No toast — the button is often one of many in a list, so the confirmation
 * belongs on the row the user clicked rather than in a global surface.
 *
 * :param path: The path to copy.
 * :param label: Tooltip text at rest.
 * :param revealOnHover: Hide until the parent ``group`` row is hovered.
 */
export function CopyPathButton({
  path,
  command,
  label: labelProp,
  revealOnHover = false,
}: CopyPathButtonProps) {
  // With a menu action, the same text as the menu copies, with feedback in place on the row.
  const target = useFileCommandTarget(path);
  const copy = command && target ? pathToCopy(target, command) : null;
  // Files-tree rows name paths relative to the browsed folder; re-attach it so
  // the copied path means the same file outside the tree.
  const base = useContext(RevealBaseContext);
  const copiedPath = copy?.text || joinBrowseLocation(base, path);
  // A relative copy of a file outside the workspace copies its absolute path, and says so.
  const label =
    labelProp ?? (command ? COPY_PATH_LABELS[copy?.absolute ? "copy-path" : command] : "Copy path");
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const timerRef = useRef<number>(0);

  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
    },
    [],
  );

  const handleClick = async (e: React.MouseEvent) => {
    // Defensive: today this button is a SIBLING of a row's clickable
    // element rather than a child, so nothing would propagate -- but the
    // directory rows in FolderTree are themselves buttons, so a future
    // placement inside one must not also open/expand the row.
    e.stopPropagation();
    window.clearTimeout(timerRef.current);
    try {
      await copyText(copiedPath);
      setCopyError(false);
      setCopied(true);
      timerRef.current = window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
      setCopyError(true);
      timerRef.current = window.setTimeout(() => setCopyError(false), 3000);
    }
  };

  // Accessible name carries the basename, not the whole path — matching
  // FileDownloadButton. A full path read out on every row is noise for a
  // screen reader, and it makes the name collide with the folder-toggle
  // buttons that legitimately contain directory segments.
  const filename = path.split("/").filter(Boolean).pop() ?? path;

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={`${label}: ${filename}`}
          className={cn(
            "transition-opacity",
            copyError
              ? "text-destructive opacity-100"
              : copied
                ? "text-green-600 opacity-100 dark:text-green-400"
                : cn(
                    "text-muted-foreground hover:bg-muted hover:text-foreground",
                    // Feedback states stay visible even on a hover-reveal row,
                    // so a click never leaves the confirmation invisible.
                    revealOnHover && "opacity-0 group-hover:opacity-100 focus-visible:opacity-100",
                  ),
          )}
          onClick={handleClick}
          data-testid="copy-path-button"
        >
          {copied ? <CheckIcon /> : <CopyIcon />}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">
        {copyError ? "Copy failed" : copied ? "Copied" : label}
      </TooltipContent>
    </Tooltip>
  );
}
