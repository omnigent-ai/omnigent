import { useState } from "react";
import { FolderPlusIcon } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useMoveToProject } from "@/hooks/useConversations";
import { cn } from "@/lib/utils";
import { ProjectPicker, ProjectRowIcon } from "./ProjectPicker";

/**
 * The breadcrumb's leading folder segment, as a Slack-style "Move
 * conversation" shortcut. Clicking the folder icon opens a searchable project
 * picker so the session can be filed, moved, or unfiled straight from the title
 * — no trip to the kebab menu. Desktop only (the tag is `hidden md:flex`);
 * mobile keeps the equivalent item in the header session menu, since the native
 * mobile shells hide the breadcrumb.
 *
 * Filed sessions show `[folder] /` with a "Currently in: ‹project›" tooltip;
 * unfiled ones show an add-to-project folder with a "Move session" tooltip.
 */
export function HeaderProjectTag({
  conversationId,
  projectName,
  projectIcon,
  showProjectName = false,
}: {
  conversationId: string;
  projectName: string | null;
  /** The filed project's emoji icon, or `null`/absent for the folder glyph. */
  projectIcon?: string | null;
  showProjectName?: boolean;
}) {
  const moveToProject = useMoveToProject();
  const [open, setOpen] = useState(false);

  const handleSelect = (project: string) => {
    setOpen(false);
    moveToProject.mutate({ id: conversationId, project });
  };

  return (
    <div
      className={cn(
        "hidden md:flex min-w-0 items-center gap-1.5 text-ui",
        !showProjectName && "shrink-0",
      )}
    >
      <DropdownMenu open={open} onOpenChange={setOpen}>
        <Tooltip>
          {/* Wrap the dropdown trigger in a real span for the tooltip: two
              `asChild` triggers merged onto the same button drop the tooltip's
              hover handlers (the pattern ViewModeToggle uses). */}
          <TooltipTrigger asChild>
            <span className="inline-flex min-w-0">
              <DropdownMenuTrigger asChild>
                <button
                  type="button"
                  data-testid="header-project-tag"
                  aria-label={projectName ? `Project: ${projectName}` : "Add to project"}
                  className={cn(
                    "breadcrumb-folder flex h-6 min-w-0 cursor-pointer items-center justify-center rounded-md text-muted-foreground opacity-100 transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none",
                    showProjectName && projectName ? "gap-1.5 px-1" : "size-6 shrink-0",
                  )}
                >
                  {projectName ? (
                    <ProjectRowIcon icon={projectIcon} className="size-4 text-[16px]" />
                  ) : (
                    <FolderPlusIcon className="size-4" />
                  )}
                  {showProjectName && projectName && (
                    <span className="max-w-48 truncate">{projectName}</span>
                  )}
                </button>
              </DropdownMenuTrigger>
            </span>
          </TooltipTrigger>
          {/* Bottom placement: the header sits at top-0, so a top-side tooltip
              would clip above the viewport edge. A filed session names its
              folder ("Currently in: …"); an unfiled one invites the move. */}
          <TooltipContent side="bottom">
            {projectName ? `Currently in: ${projectName}` : "Move session"}
          </TooltipContent>
        </Tooltip>
        <DropdownMenuContent
          align="start"
          className="min-w-56"
          // Don't return focus to the folder button on close: Radix opens the
          // tooltip on focus, so refocusing the trigger makes "Move session"
          // pop up every time the dropdown is dismissed (even by an outside
          // click, with the pointer nowhere near the tag).
          onCloseAutoFocus={(event) => event.preventDefault()}
        >
          <ProjectPicker currentProject={projectName} onSelect={handleSelect} />
        </DropdownMenuContent>
      </DropdownMenu>
      <span aria-hidden className="shrink-0 text-muted-foreground opacity-40">
        /
      </span>
    </div>
  );
}
