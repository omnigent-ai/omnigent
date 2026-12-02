import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { personDisplayName } from "./personaMentions";
import { PersonAvatar, personTitle, RequesterName } from "./TicketActor";
import { useProjectMemberIds } from "./useProjectPeople";

/**
 * Picks the person a ticket belongs to: the project's owner or a shared member. Hidden
 * on a project nobody else shares, where its owner is the only choice.
 */
export function TicketOwnerPicker({
  projectId,
  value,
  viewer,
  onChange,
  disabled = false,
  className,
}: {
  projectId: string | null;
  /** The ticket's `owner_id`; null on tickets from before requesters were recorded. */
  value: string | null;
  viewer: string | null;
  onChange: (ownerId: string) => void;
  disabled?: boolean;
  /** Replaces the row's flex layout, e.g. `contents` to place its label and picker in a grid. */
  className?: string;
}) {
  const members = useProjectMemberIds(projectId);
  if (members.length < 2) return null;
  // An outside requester or a former member still shows, so the ticket can be handed on.
  const other = value !== null && !members.includes(value) ? value : null;
  return (
    <div className={className ?? "flex items-center gap-2 text-sm"}>
      <span className="text-muted-foreground">Owner</span>
      <Select
        value={value ?? ""}
        disabled={disabled}
        onValueChange={(next) => {
          if (next && next !== value) onChange(next);
        }}
      >
        <SelectTrigger
          size="sm"
          aria-label="Ticket owner"
          data-testid="ticket-owner-picker"
          className="h-7 max-w-56 shrink-0 border-border/60 bg-muted/30"
        >
          <SelectValue placeholder="No owner" />
        </SelectTrigger>
        <SelectContent>
          {other && (
            <SelectItem value={other} disabled>
              <RequesterName requestedBy={other} viewer={viewer} />
            </SelectItem>
          )}
          {members.map((userId) => (
            <SelectItem key={userId} value={userId} title={personTitle(userId)}>
              <PersonAvatar userId={userId} className="size-4 text-[8px]" />
              <span className="truncate">
                {personDisplayName(userId)}
                {userId === viewer && <span className="text-muted-foreground"> (you)</span>}
              </span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}
