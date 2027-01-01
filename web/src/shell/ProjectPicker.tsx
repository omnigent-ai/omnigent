import { projectAfterCreateConflict } from "@/lib/projectsApi";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { CheckIcon, FolderIcon, PlusIcon, SearchIcon } from "lucide-react";
import { LucideProjectIcon } from "@/components/LucideProjectIcon";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { useProjects, useCreateProject } from "@/hooks/useConversations";
import { projectColorValue } from "@/lib/projectColors";
import { cn } from "@/lib/utils";
import { showToast } from "@/components/ui/toast";
import { canCreateProject, projectsMatching } from "./projectChoices";

/**
 * Leading visual for a project row: the project's emoji icon when set,
 * otherwise its lucide icon (or a folder glyph) in its palette color, muted
 * when it has none. Decorative only — row names carry the semantics.
 *
 * Defaults to the `size-3.5` (14px) footprint the dropdown and sidebar rows
 * use; callers pass `className` to resize both branches together (the header
 * breadcrumb overrides to `size-4`/`text-[16px]`). The emoji matches the
 * folder's box and centers, so a resized icon column stays aligned.
 */
export function ProjectRowIcon({
  icon,
  lucideIcon,
  color,
  className,
}: {
  icon?: string | null;
  lucideIcon?: string | null;
  color?: string | null;
  className?: string;
}) {
  const folderColor = projectColorValue(color, useResolvedThemeMode());
  return icon ? (
    // Emoji advance-widths vary per glyph; a fixed centered box keeps the
    // trailing label's left edge aligned with the folder-fallback rows.
    <span
      aria-hidden="true"
      className={cn(
        "inline-flex size-3.5 shrink-0 items-center justify-center text-[14px] leading-none",
        className,
      )}
      data-testid="project-icon"
    >
      {icon}
    </span>
  ) : (
    <LucideProjectIcon
      iconName={lucideIcon}
      fallback={FolderIcon}
      aria-hidden="true"
      data-project-color={folderColor ? (color ?? undefined) : undefined}
      className={cn("size-3.5 shrink-0 text-muted-foreground", className)}
      style={{ color: folderColor }}
    />
  );
}

/**
 * Searchable list of projects to file a session into, rendered inside a
 * dropdown/submenu. Selecting a project calls `onSelect(name)`; the "Remove
 * from …" row (shown only when already filed) calls `onSelect("")` to unfile.
 * A typed name with no exact match explicitly creates a project before selection.
 *
 * Shared by the desktop title folder-tag shortcut (HeaderProjectTag) and the
 * mobile session menu's in-place project view (HeaderConversationMenu).
 */
export function ProjectPicker({
  currentProject,
  onSelect,
  onCreate,
}: {
  currentProject: string | null;
  onSelect: (project: string, projectId?: string) => void;
  /** Forms can defer their explicit creation until the user submits. */
  onCreate?: (name: string) => void;
}) {
  const { data: projects = [] } = useProjects();
  const createProject = useCreateProject({ retryRateLimited: false });
  const createQueryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const trimmed = search.trim();
  const filtered = projectsMatching(projects, search);
  // Offer create only when the typed name isn't already an exact project.
  const canCreate = canCreateProject(projects, search);
  const current = projects.find((project) => project.name === currentProject);

  return (
    <>
      <div className="flex items-center gap-2 border-b px-2 py-1.5">
        <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
        <input
          aria-label="Search or create project"
          className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
          placeholder="Search or create project"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          onKeyDown={(event) => event.stopPropagation()}
        />
      </div>
      <div className="max-h-48 overflow-y-auto">
        {filtered.map((project) => (
          <DropdownMenuItem
            key={project.name}
            className="px-2 py-1"
            textValue={project.name}
            onSelect={() => onSelect(project.name)}
          >
            <ProjectRowIcon
              icon={project.icon}
              lucideIcon={project.lucide_icon}
              color={project.color}
            />
            <span className="flex-1 truncate text-left">{project.name}</span>
            {currentProject === project.name && (
              <CheckIcon className="size-3.5 shrink-0 text-primary" />
            )}
          </DropdownMenuItem>
        ))}
        {filtered.length === 0 && !canCreate && (
          <p className="px-2 py-1.5 text-sm text-muted-foreground">No projects yet.</p>
        )}
      </div>
      {canCreate && (
        <div className="border-t pt-1">
          <DropdownMenuItem
            className="px-2 py-1"
            disabled={createProject.isPending}
            onSelect={async () => {
              if (onCreate) {
                onCreate(trimmed);
                return;
              }
              try {
                const project = await createProject
                  .mutateAsync({ name: trimmed })
                  .catch(async (error: unknown) => {
                    const recovered = await projectAfterCreateConflict(trimmed, error);
                    void createQueryClient.invalidateQueries({ queryKey: ["projects"] });
                    return recovered;
                  });
                onSelect(project.name, project.id);
              } catch (error) {
                showToast(
                  `Couldn't create the project: ${error instanceof Error ? error.message : String(error)}`,
                );
              }
            }}
          >
            <PlusIcon className="size-3.5 shrink-0 text-muted-foreground" />
            Create{" "}
            <span className="truncate rounded bg-muted px-1 py-0.5 font-mono text-[0.95em]">
              {trimmed}
            </span>
          </DropdownMenuItem>
        </div>
      )}
      {currentProject && (
        <div className="border-t pt-1">
          <DropdownMenuItem
            className="px-2 py-1"
            textValue={`Remove from ${currentProject}`}
            onSelect={() => onSelect("")}
          >
            <ProjectRowIcon
              icon={current?.icon}
              lucideIcon={current?.lucide_icon}
              color={current?.color}
            />
            Remove from{" "}
            <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em]">
              {currentProject}
            </span>
          </DropdownMenuItem>
        </div>
      )}
    </>
  );
}
