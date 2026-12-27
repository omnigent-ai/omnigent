import { InfoIcon } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  dismissWorkspaceTrust,
  useWorkspaceTrustDismissed,
  workspaceTrustShortCopy,
} from "@/lib/workspaceTrustDisclosure";

/**
 * A muted info trigger that discloses the folder-trust behavior of the selected
 * harness. Opening it shows the full copy and, when *folderKey* is known, a
 * per-folder dismiss action. The notice is informational and non-blocking.
 */
export function WorkspaceTrustNotice({
  disclosure,
  displayName,
  testId,
  layout = "icon",
  side = "bottom",
  align = "start",
  folderKey = null,
}: {
  disclosure: string;
  displayName: string;
  testId: string;
  /** `icon` is a bare info button for a picker row; `line` leads with the short copy. */
  layout?: "icon" | "line";
  side?: "top" | "bottom";
  align?: "start" | "end";
  /** Identity of the folder the session or automation runs in; null offers no dismissal. */
  folderKey?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const dismissed = useWorkspaceTrustDismissed(folderKey);
  const shortCopy = workspaceTrustShortCopy(displayName);
  if (dismissed) return null;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        {layout === "line" ? (
          <button
            type="button"
            className="flex max-w-full min-w-0 cursor-pointer items-center gap-1.5 rounded-sm py-0.5 text-left text-xs text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/50"
            aria-label={`${shortCopy}: show details`}
            aria-expanded={open}
            data-testid={`${testId}-trigger`}
          >
            <InfoIcon className="size-3.5 shrink-0" aria-hidden="true" />
            <span className="min-w-0 truncate">{shortCopy}</span>
            <span className="shrink-0 underline decoration-dotted underline-offset-2">
              {open ? "Hide" : "Details"}
            </span>
          </button>
        ) : (
          <button
            type="button"
            className="inline-flex size-6 shrink-0 cursor-pointer items-center justify-center rounded-sm text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/50"
            aria-label={`${shortCopy}: show details`}
            aria-expanded={open}
            data-testid={`${testId}-trigger`}
          >
            <InfoIcon className="size-3.5 shrink-0" aria-hidden="true" />
          </button>
        )}
      </PopoverTrigger>
      <PopoverContent
        side={side}
        align={align}
        sideOffset={4}
        collisionPadding={16}
        className="w-80 max-w-[calc(100vw-2rem)] text-xs leading-relaxed text-muted-foreground max-md:p-0"
        data-testid={testId}
      >
        <div className="max-md:rounded-lg max-md:bg-card-solid max-md:p-2.5">
          {disclosure}
          {folderKey !== null && (
            <div className="mt-2 border-t border-border pt-2">
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={() => {
                  dismissWorkspaceTrust(folderKey);
                  setOpen(false);
                }}
                data-testid={`${testId}-dismiss`}
              >
                Don't show again for this folder
              </Button>
            </div>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
