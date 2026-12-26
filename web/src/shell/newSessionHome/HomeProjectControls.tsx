// The home composer's controls while a starter card puts it in project mode.

import { forwardRef, useEffect, useRef, useState, type ComponentPropsWithoutRef } from "react";
import {
  CircleAlertIcon,
  FolderIcon,
  FolderOpenIcon,
  FolderPlusIcon,
  InfoIcon,
  Loader2Icon,
  PencilIcon,
  XIcon,
} from "lucide-react";
import { ComposerWorkspaceTrigger } from "@/components/composer/ComposerControls";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { PROJECT_FOLDER_PARENT, projectFolderSlug } from "@/lib/projectFolder";
import { cn } from "@/lib/utils";
import type { HomeProjectDraft, HomeProjectError, HomeProjectPhase } from "./useHomeProject";

/** The project's tag and name; clicking the name renames it. */
export function HomeProjectName({
  name,
  disabled,
  onRename,
}: {
  name: string;
  disabled: boolean;
  onRename: (name: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  // Enter or Escape settles the edit, so the blur as the input unmounts changes nothing.
  const settled = useRef(false);
  // Enter or Escape hands focus back to the name; a blur leaves it where the user moved it.
  const refocus = useRef(false);
  const nameButton = useRef<HTMLButtonElement>(null);
  // The name when editing began: an untouched submit isn't a rename if the name changes.
  const editStartName = useRef(name);
  useEffect(() => {
    if (editing || !refocus.current) return;
    refocus.current = false;
    nameButton.current?.focus();
  }, [editing]);
  const finish = (value: string | null, fromKey = false) => {
    if (settled.current) return;
    settled.current = true;
    refocus.current = fromKey;
    setEditing(false);
    const trimmed = value?.trim();
    if (trimmed && trimmed !== editStartName.current) onRename(trimmed);
  };
  return (
    <>
      <span
        className="home-project-tag"
        title="New project"
        data-testid="home-project-tag"
        aria-hidden="true"
      >
        <FolderPlusIcon className="size-3.5" />
      </span>
      {editing && !disabled ? (
        <input
          aria-label="Project name"
          defaultValue={name}
          autoFocus
          onFocus={(event) => event.currentTarget.select()}
          maxLength={200}
          className="home-project-name-input h-6 w-56 min-w-0 rounded-md border bg-background px-1.5 text-xs font-medium text-foreground outline-none"
          data-testid="home-project-name-input"
          onKeyDown={(event) => {
            if (isImeCompositionKeyEvent(event)) return;
            if (event.key === "Enter") {
              event.preventDefault();
              finish(event.currentTarget.value, true);
            } else if (event.key === "Escape") {
              event.preventDefault();
              event.stopPropagation();
              finish(null, true);
            }
          }}
          onBlur={(event) => finish(event.currentTarget.value)}
        />
      ) : (
        <button
          ref={nameButton}
          type="button"
          className="inline-flex h-6 min-w-0 max-w-[40%] cursor-pointer items-center gap-1.5 rounded-md px-1.5 text-xs font-medium text-foreground transition-colors hover:bg-muted disabled:cursor-default disabled:opacity-50"
          title="Rename the project"
          aria-label={`Project name: ${name}. Rename`}
          disabled={disabled}
          onClick={() => {
            settled.current = false;
            editStartName.current = name;
            setEditing(true);
          }}
          data-testid="home-project-name"
        >
          <span className="min-w-0 truncate">{name}</span>
          <PencilIcon className="size-3 shrink-0 opacity-70" aria-hidden="true" />
        </button>
      )}
      <span className="text-xs text-muted-foreground/60" aria-hidden="true">
        ·
      </span>
    </>
  );
}

function folderName(path: string): string {
  const parts = path.replace(/[\\/]+$/, "").split(/[\\/]/);
  return parts[parts.length - 1] || path;
}

/** Where the project lives: a new folder named for it, or the composer's current folder. */
export function HomeProjectFolderMenu({
  draft,
  currentFolder,
  disabled,
  onChoose,
  onBrowse,
}: {
  draft: HomeProjectDraft;
  /** The composer's folder, or `null` when none is chosen yet. */
  currentFolder: string | null;
  disabled: boolean;
  onChoose: (folder: HomeProjectDraft["folder"]) => void;
  /** Opens the folder picker; a confirmed folder becomes the current one. */
  onBrowse: () => void;
}) {
  const [open, setOpen] = useState(false);
  const newPath = `${PROJECT_FOLDER_PARENT}/${projectFolderSlug(draft.name)}`;
  const isNew = draft.folder === "new" || currentFolder === null;
  const path = isNew ? newPath : currentFolder;
  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      <DropdownMenuTrigger asChild disabled={disabled}>
        <ComposerWorkspaceTrigger
          kind="directory"
          label={isNew ? `${projectFolderSlug(draft.name)} (new folder)` : folderName(path)}
          tooltip={`Where the project lives: ${path}`}
          menuOpen={open}
          disabled={disabled}
          data-testid="home-project-folder"
        />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="w-max min-w-60 max-w-[calc(100vw-2rem)]">
        <DropdownMenuRadioGroup
          value={isNew ? "new" : "current"}
          onValueChange={(value) => onChoose(value === "current" ? "current" : "new")}
        >
          <DropdownMenuRadioItem value="new" data-testid="home-project-folder-new">
            <FolderPlusIcon aria-hidden="true" />
            <span className="flex min-w-0 flex-col">
              <span>New folder</span>
              <span className="truncate text-xs text-muted-foreground">{newPath}</span>
            </span>
          </DropdownMenuRadioItem>
          {currentFolder !== null && (
            <DropdownMenuRadioItem value="current" data-testid="home-project-folder-current">
              <FolderIcon aria-hidden="true" />
              <span className="flex min-w-0 flex-col">
                <span>{folderName(currentFolder)}</span>
                <span className="truncate text-xs text-muted-foreground">{currentFolder}</span>
              </span>
            </DropdownMenuRadioItem>
          )}
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={onBrowse} data-testid="home-project-folder-browse">
          <FolderOpenIcon aria-hidden="true" />
          Choose another folder…
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Leaves project mode; the prompt stays. */
export function HomeProjectCloseButton({
  disabled,
  onClick,
}: {
  disabled: boolean;
  onClick: () => void;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          className="ml-auto shrink-0 text-muted-foreground"
          aria-label="Don’t create a project"
          disabled={disabled}
          onClick={onClick}
          data-testid="home-project-close"
        >
          <XIcon />
        </Button>
      </TooltipTrigger>
      <TooltipContent>Start an ordinary session instead</TooltipContent>
    </Tooltip>
  );
}

const PHASE_LABEL: Record<HomeProjectPhase, string> = {
  creating: "Creating project…",
  starting: "Starting Lead…",
};

/** Send, while the composer creates a project. */
export const HomeProjectSendButton = forwardRef<
  HTMLButtonElement,
  Omit<ComponentPropsWithoutRef<typeof Button>, "children"> & { phase: HomeProjectPhase | null }
>(function HomeProjectSendButton({ phase, className, ...props }, ref) {
  const label = phase === null ? "Create project" : PHASE_LABEL[phase];
  return (
    <Button
      ref={ref}
      type="submit"
      size="sm"
      className={cn(
        "home-project-send h-8 shrink-0 rounded-lg md:h-7",
        phase !== null && "disabled:opacity-100",
        className,
      )}
      aria-label={label}
      aria-busy={phase !== null}
      data-composer-action="send"
      {...props}
    >
      {phase === null ? (
        <FolderPlusIcon aria-hidden="true" />
      ) : (
        <Loader2Icon className="animate-spin" aria-hidden="true" />
      )}
      {label}
    </Button>
  );
});

/** What Create project does, or why it failed, under the composer. */
export function HomeProjectNote({
  name,
  hostLabel,
  modeReset,
  modeLabel,
  error,
  leadIssue,
  defaultProfile = false,
  retryDisabled,
  onRetry,
}: {
  name: string;
  /** The host picker's label; `null` until a host or sandbox is chosen. */
  hostLabel: string | null;
  /** The approval-skipping mode the project replaced, if any. */
  modeReset: string | null;
  /** The mode the composer uses now. */
  modeLabel: string;
  error: HomeProjectError | null;
  /** Why the project's Lead couldn't start with the composer's settings. */
  leadIssue: string | null;
  /** The sandbox provider has profiles, and the project's sandboxes use its default. */
  defaultProfile?: boolean;
  retryDisabled: boolean;
  onRetry: () => void;
}) {
  if (error !== null) {
    return (
      <p
        className="home-project-note home-project-note-error text-sm"
        role="alert"
        data-testid="home-project-error"
      >
        <CircleAlertIcon className="size-4 shrink-0" aria-hidden="true" />
        <span>
          {error.message}
          {error.retryable && (
            <button
              type="button"
              className="home-project-retry"
              disabled={retryDisabled}
              onClick={onRetry}
              data-testid="home-project-retry"
            >
              Try again
            </button>
          )}
        </span>
      </p>
    );
  }
  if (leadIssue !== null) {
    return (
      <p className="home-project-note text-sm" role="status" data-testid="home-project-lead-issue">
        <InfoIcon className="size-4 shrink-0" aria-hidden="true" />
        <span>{leadIssue}</span>
      </p>
    );
  }
  return (
    <p className="home-project-note text-sm" data-testid="home-project-note">
      <InfoIcon className="size-4 shrink-0" aria-hidden="true" />
      <span>
        Creates the Factory project <b>“{name}”</b>
        {hostLabel === null ? "" : ` on ${hostLabel.replace(/^This\b/, "this")}`} and sends this to
        its Lead. Nothing runs until you agree to the Lead’s plan.
        {defaultProfile && " Projects use the sandbox provider’s default profile."}
        {modeReset !== null &&
          ` Projects don’t skip approvals, so it uses ${modeLabel} instead of ${modeReset}.`}
      </span>
    </p>
  );
}
