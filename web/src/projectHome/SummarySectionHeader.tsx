import { createContext, useContext, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { InfoIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipTrigger, TooltipProvider } from "@/components/ui/tooltip";

export const SectionHeaderTarget = createContext<HTMLElement | null>(null);

/** A section's title, optional explanation, and actions. */
export function SummarySectionHeader({
  title,
  about,
  actions,
  inline = false,
}: {
  title: string;
  about?: string;
  actions?: ReactNode;
  inline?: boolean;
}) {
  const target = useContext(SectionHeaderTarget);
  const header = (
    // Narrow pages let the actions drop below the title instead of squeezing it out.
    <header className="flex min-h-16 shrink-0 flex-wrap items-center gap-x-3 gap-y-2 pb-4 @min-[48rem]/sections:h-16 @min-[48rem]/sections:flex-nowrap">
      <div className="flex min-w-0 items-center gap-2">
        <h2 className="truncate text-lg font-medium">{title}</h2>
        {about && (
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label={`About ${title}`}
                  className="inline-flex size-6 shrink-0 items-center justify-center rounded-full text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <InfoIcon aria-hidden className="size-4" />
                </button>
              </TooltipTrigger>
              <TooltipContent className="max-w-72">{about}</TooltipContent>
            </Tooltip>
          </TooltipProvider>
        )}
      </div>
      {actions && (
        <div className="ml-auto flex flex-wrap items-center justify-end gap-2 @min-[48rem]/sections:shrink-0 @min-[48rem]/sections:flex-nowrap">
          {actions}
        </div>
      )}
    </header>
  );
  return target && !inline ? createPortal(header, target) : header;
}
