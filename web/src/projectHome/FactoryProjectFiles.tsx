import { useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { FolderIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { cn } from "@/lib/utils";
import { canEditBoard, factoryKeys } from "@/lib/factoryApi";
import { isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { ProjectFilesView } from "./ProjectFilesView";
import { useProjectComposerStore } from "./ProjectHomeHeader";
import { PROJECT_PANEL_CHAT_PARAM, PROJECT_PANEL_TICKET_PARAM } from "./projectHomeNavigation";
import { readFactorySettings, useFactoryProject } from "./useFactoryProject";

/** Beside the shell's header and page, so the divider spans the whole Factory project. */
export function FactoryProjectFiles({
  projectName,
  onPhoneCoverChange,
}: {
  projectName: string;
  onPhoneCoverChange?: (covered: boolean) => void;
}) {
  const { projectId, canCreateSession } = useFactoryProject(projectName);
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId ?? ""),
    enabled: projectId !== null,
    retry: false,
    staleTime: 30_000,
  });
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const phone = useIsMobileViewport();
  const composerOpen = useProjectComposerStore((state) => state.open) && !phone && canCreateSession;
  const open =
    search.get("view") === "files" && !search.has(PROJECT_PANEL_TICKET_PARAM) && !composerOpen;
  const tool = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => {
    const next = new URLSearchParams(search);
    next.delete("view");
    replaceSearch(next);
    tool.current?.focus();
  }, [search, replaceSearch]);
  const available = projectId !== null && settings.data !== undefined;
  const coversPage = available && open && phone;
  useLayoutEffect(() => {
    onPhoneCoverChange?.(coversPage);
    return () => onPhoneCoverChange?.(false);
  }, [coversPage, onPhoneCoverChange]);
  useEffect(() => {
    if (!available || !open) return;
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented || isKeyOwningOverlayOpen()) return;
      if (event.target instanceof HTMLElement && isTextEntry(event.target)) return;
      event.preventDefault();
      close();
    }
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [available, open, close]);
  if (!available) return null;
  const level = settings.data.permission_level;
  return (
    <div
      className={cn("flex min-h-0 min-w-0", coversPage ? "flex-1" : "shrink-0")}
      data-testid="factory-project-tools"
    >
      {open && (
        <aside
          id={`factory-project-files-${projectId}`}
          aria-label="Files"
          data-escape-owner=""
          className="flex min-h-0 min-w-0 flex-1 flex-col border-l md:w-[28rem] md:max-w-[45vw] md:flex-none"
        >
          <ProjectFilesView
            key={projectId}
            projectId={projectId}
            projectName={projectName}
            canEdit={canEditBoard(level)}
            level={level}
            onClose={close}
          />
        </aside>
      )}
      <nav aria-label="Project tools" className="flex shrink-0 flex-col border-l px-2">
        <div className="flex h-[76px] shrink-0 items-center justify-center md:h-26 md:pt-8">
          <Button
            ref={tool}
            size="icon"
            variant={open ? "secondary" : "ghost"}
            aria-label="Files"
            title="Files"
            aria-expanded={open}
            aria-controls={open ? `factory-project-files-${projectId}` : undefined}
            onClick={() => {
              if (open) close();
              else {
                const next = new URLSearchParams(search);
                next.set("view", "files");
                next.delete(PROJECT_PANEL_TICKET_PARAM);
                next.delete(PROJECT_PANEL_CHAT_PARAM);
                useProjectComposerStore.getState().setOpen(false);
                replaceSearch(next);
              }
            }}
          >
            <FolderIcon className="size-5" />
          </Button>
        </div>
      </nav>
    </div>
  );
}
