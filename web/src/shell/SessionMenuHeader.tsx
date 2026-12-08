import { ArchiveIcon, FolderIcon } from "lucide-react";
import { PresenceAvatars } from "@/components/PresenceAvatars";
import { Badge } from "@/components/ui/badge";
import { DropdownMenuLabel, DropdownMenuSeparator } from "@/components/ui/dropdown-menu";
import { basename } from "./WorkspacePicker";

export function SessionMenuHeader({
  title,
  workingDirectory,
  archived = false,
}: {
  title: string;
  workingDirectory?: string | null;
  archived?: boolean;
}) {
  return (
    <>
      <DropdownMenuLabel className="flex items-center gap-2 px-2.5 pb-1.5 text-foreground">
        <span className="min-w-0 flex-1 truncate">{title}</span>
        {archived && (
          <Badge
            variant="outline"
            className="gap-1 border-warning/40 bg-warning/10 text-xs font-medium text-warning"
          >
            <ArchiveIcon aria-hidden className="size-3" />
            Archived
          </Badge>
        )}
        <PresenceAvatars />
      </DropdownMenuLabel>
      {workingDirectory && (
        <DropdownMenuLabel
          className="flex items-center gap-2.5 px-2.5 py-2 text-ui font-normal text-popover-foreground"
          title={workingDirectory}
          aria-label={`Working directory: ${workingDirectory}`}
        >
          <FolderIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden />
          <span className="min-w-0 truncate">{basename(workingDirectory)}</span>
        </DropdownMenuLabel>
      )}
      <DropdownMenuSeparator />
    </>
  );
}
