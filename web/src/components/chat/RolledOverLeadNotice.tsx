import { ArrowRightIcon, HistoryIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useNavigate } from "@/lib/routing";
import { carrySessionDraft, useHasSessionDraft } from "@/lib/sessionDrafts";
import { cn } from "@/lib/utils";
import { CHAT_COLUMN_WIDTH } from "@/pages/chatLayout";

/**
 * Shown above the composer of a Lead that was rolled over: its history stays
 * readable here, and the button opens the current Lead with any unsent draft.
 */
export function RolledOverLeadNotice({
  sessionId,
  currentLeadId,
}: {
  sessionId: string;
  currentLeadId: string;
}) {
  const navigate = useNavigate();
  const hasDraft = useHasSessionDraft(sessionId);
  return (
    <div className={cn("mx-auto mb-2 flex w-full justify-center px-6", CHAT_COLUMN_WIDTH)}>
      <div
        role="status"
        aria-live="polite"
        data-testid="rolled-over-lead-notice"
        className={cn(
          "flex w-full items-center gap-2.5 rounded-xl border px-3.5 py-2 text-ui",
          "border-border bg-muted/60 text-foreground",
        )}
      >
        <HistoryIcon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <p className="min-w-0 flex-1">
          This Lead was rolled over and is kept here as history.
          {hasDraft ? " Your unsent draft goes with you." : ""}
        </p>
        <Button
          size="sm"
          onClick={() => {
            carrySessionDraft(sessionId, currentLeadId);
            navigate(`/c/${currentLeadId}`);
          }}
        >
          Go to the current Lead
          <ArrowRightIcon className="size-3.5" aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}
