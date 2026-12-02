import { useState } from "react";
import { ArrowRightIcon, ChevronDownIcon, XIcon } from "lucide-react";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Link } from "@/lib/routing";
import { projectHomePath } from "@/projectHome/projectHomeNavigation";
import { useProjectRef } from "@/projectHome/projectRoute";
import { cn } from "@/lib/utils";
import { ProjectRowIcon } from "./ProjectPicker";

/**
 * A phone conversation's session title, under the header's controls, with its project above
 * it, so both stay in view while reading. Tapping it shows the full names and a project link.
 */
export function PhoneSessionTitle({
  title,
  projectName,
  projectIcon,
}: {
  title: string;
  projectName: string | null;
  projectIcon?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const label = projectName ? `${title}, in ${projectName}` : title;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={`Session: ${label}. Show full names`}
          data-testid="phone-session-title"
          className="absolute inset-x-4 top-[72px] isolate flex h-12 items-center gap-2 rounded-2xl pr-3 pl-3.5 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <OmniGlassSurface borderRadius={16} className="-z-10" />
          <span className="flex min-w-0 flex-1 flex-col">
            {projectName && (
              <span className="flex min-w-0 items-center gap-1 text-xs leading-4 text-muted-foreground">
                <ProjectRowIcon icon={projectIcon} className="size-3 text-[12px]" />
                <span className="truncate">{projectName}</span>
              </span>
            )}
            <span className="truncate text-[15px] leading-5 font-semibold text-foreground">
              {title}
            </span>
          </span>
          <ChevronDownIcon
            aria-hidden
            className={cn(
              "size-4 shrink-0 text-muted-foreground transition-transform",
              open && "rotate-180",
            )}
          />
        </button>
      </PopoverTrigger>
      {/* Opens just below the row, so the row stays readable above it. */}
      <PopoverContent
        align="center"
        sideOffset={8}
        className="w-[calc(100vw-2rem)] max-w-md rounded-2xl p-0"
        aria-label="Session and project"
      >
        <div className="flex items-start gap-1 pt-2.5 pr-1 pl-4">
          <span className="flex min-w-0 flex-1 items-center gap-1.5 pt-2 text-sm text-muted-foreground">
            {projectName && (
              <>
                <ProjectRowIcon icon={projectIcon} className="size-3.5" />
                <span className="break-words">{projectName}</span>
              </>
            )}
          </span>
          <Button
            variant="ghost"
            size="icon"
            className="size-11 shrink-0 rounded-full"
            aria-label="Close"
            onClick={() => setOpen(false)}
          >
            <XIcon className="size-5" />
          </Button>
        </div>
        <p className="px-4 pb-3 text-base leading-snug font-semibold break-words text-foreground">
          {title}
        </p>
        {projectName && <OpenProjectLink projectName={projectName} onOpen={() => setOpen(false)} />}
      </PopoverContent>
    </Popover>
  );
}

function OpenProjectLink({ projectName, onOpen }: { projectName: string; onOpen: () => void }) {
  const projectRef = useProjectRef(projectName);
  return (
    <div className="border-t border-border/60 px-2 py-1.5">
      <Link
        to={projectHomePath(projectRef)}
        onClick={onOpen}
        className="flex min-h-11 items-center gap-1.5 rounded-lg px-2 text-sm font-semibold text-brand-accent hover:bg-accent"
      >
        Open project
        <ArrowRightIcon aria-hidden className="size-4" />
      </Link>
    </div>
  );
}
