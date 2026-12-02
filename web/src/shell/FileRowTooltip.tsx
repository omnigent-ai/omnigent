import type { ReactElement } from "react";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useNow } from "@/hooks/useNow";
import type { WorkspaceChangedFile } from "@/hooks/useWorkspaceChangedFiles";
import { absoluteTime, longRelativeTime } from "@/lib/relativeTime";
import { formatBytes, gitStatusLabel } from "./fileStatusUtils";

interface FileRowTooltipProps {
  children: ReactElement;
  path: string;
  status?: WorkspaceChangedFile["status"];
  linesAdded?: number | null;
  linesRemoved?: number | null;
  modifiedAt: number | null;
  bytes: number | null;
}

function EditedTime({ modifiedAt }: { modifiedAt: number }) {
  const now = useNow();
  const timestampMs = modifiedAt * 1000;
  return (
    <div className="text-muted-foreground">
      Edited {longRelativeTime(timestampMs, now.getTime())} · {absoluteTime(timestampMs)}
    </div>
  );
}

export function FileRowTooltip({
  children,
  path,
  status,
  linesAdded,
  linesRemoved,
  modifiedAt,
  bytes,
}: FileRowTooltipProps) {
  const diff = [linesAdded != null && `+${linesAdded}`, linesRemoved != null && `−${linesRemoved}`]
    .filter(Boolean)
    .join(" ");
  const details = [
    status ? gitStatusLabel(status) : null,
    diff,
    bytes !== null ? formatBytes(bytes) : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <Tooltip delayDuration={600} disableHoverableContent>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent
        side="bottom"
        align="start"
        collisionPadding={8}
        data-noninteractive-tooltip
        className="block max-w-[min(28rem,90vw)] space-y-0.5 px-3 py-2 text-xs"
      >
        <div className="wrap-anywhere font-medium">{path}</div>
        {details && <div className="text-muted-foreground">{details}</div>}
        {modifiedAt != null && <EditedTime modifiedAt={modifiedAt} />}
      </TooltipContent>
    </Tooltip>
  );
}
