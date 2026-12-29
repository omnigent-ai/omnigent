// An automation change's review on its approval card. A pending update shows what it changes
// in the task as stored now; anything else shows its instructions folded to a few lines.

import { useQuery } from "@tanstack/react-query";
import { ChevronRightIcon } from "lucide-react";
import { useState } from "react";
import { taskMachineLabel } from "@/components/scheduled/taskMachineLabel";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { useHosts } from "@/hooks/useHosts";
import { retryRunStats, scheduledTaskKey } from "@/hooks/useScheduledTasks";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { sandboxOptionLabel } from "@/lib/capabilities";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { parseSavedWorkflowRun } from "@/lib/savedWorkflowRun";
import {
  compareScheduledTaskSettings,
  type ScheduledTaskPlacement,
  type ScheduledTaskReview,
} from "@/lib/scheduledTaskReview";
import { getScheduledTask } from "@/lib/scheduledTasksApi";
import { TextLineDiff } from "@/projectHome/TextLineDiff";
import { ElicitationMessage } from "./ElicitationMessage";

const INSTRUCTIONS_BOX = "rounded bg-muted px-2 py-1";
const INSTRUCTIONS_TEXT = "font-mono text-sm text-foreground whitespace-pre-wrap break-words";

export function ScheduledTaskChangeReview({
  review,
  pending,
}: {
  review: ScheduledTaskReview;
  pending: boolean;
}) {
  // Kept here so the full text stays open when the stored task arrives and the view changes.
  const [showFull, setShowFull] = useState(false);
  // Once answered, the stored task may already hold the new text, so only a pending update compares.
  const taskId = pending && review.storedAsIs ? review.taskId : null;
  const instructions = { text: review.instructions, open: showFull, onOpenChange: setShowFull };
  return (
    <>
      <ElicitationMessage message={review.summary} className="whitespace-pre-line" />
      {taskId === null ? (
        <Instructions {...instructions} folded />
      ) : (
        <StoredTaskChanges review={review} taskId={taskId} instructions={instructions} />
      )}
    </>
  );
}

interface InstructionsProps {
  text: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/** The update's changes to the task as the server has it now; folded instructions until then. */
function StoredTaskChanges({
  review,
  taskId,
  instructions,
}: {
  review: ScheduledTaskReview;
  taskId: string;
  instructions: InstructionsProps;
}) {
  const task = useQuery({
    queryKey: scheduledTaskKey(taskId),
    queryFn: () => getScheduledTask(taskId),
    staleTime: 0,
    // The shared rule can't see that a task error for a missing or hidden task is final.
    retry: (failures, error) => isRetryableRequestError(error) && retryRunStats(failures, error),
  });
  // A copy cached before this card may predate an earlier change, so compare a fresh read only.
  const current = task.isFetchedAfterMount && task.status === "success" ? task.data : null;
  const compared = current && compareScheduledTaskSettings(review.summary, current);
  const machine = compared?.machine;
  // Host names only for a move to or from a pinned host; the chat page usually has the list.
  const { data: hosts } = useHosts({
    enabled:
      machine != null &&
      [machine.from, machine.to].some(
        ({ executionTarget, hostId }) => executionTarget === "connected_host" && hostId !== null,
      ),
  });
  const info = useServerInfo();
  if (current === null || compared === null) {
    return (
      <>
        {task.isError && (
          <p className="text-sm text-muted-foreground">
            Couldn&apos;t load this automation, so its changes can&apos;t be shown.
          </p>
        )}
        <Instructions {...instructions} folded />
      </>
    );
  }
  const { unchanged } = compared;
  const sandboxLabel = sandboxOptionLabel(info !== "loading" ? info.sandbox_provider : null);
  const machineLabel = (placement: ScheduledTaskPlacement) =>
    taskMachineLabel({ ...placement, viewerRole: current.viewerRole }, hosts, sandboxLabel);
  const changed = machine
    ? [
        ...compared.changed,
        { label: "Machine", from: machineLabel(machine.from), to: machineLabel(machine.to) },
      ]
    : compared.changed;
  const sameText = current.prompt === review.instructions;
  // A new agent may start a saved workflow another way, so the server can rewrite its run.
  const rewritable =
    sameText && parseSavedWorkflowRun(current.prompt) !== null && !unchanged.includes("Agent");
  return (
    <div className="flex flex-col gap-2 text-sm" data-testid="scheduled-task-changes">
      {(changed.length > 0 || unchanged.length > 0) && (
        <ul className="flex flex-col gap-0.5">
          {changed.map(({ label, from, to }) => (
            <li key={label}>
              {label}: <code className="font-mono">{from}</code> →{" "}
              <code className="font-mono">{to}</code>
            </li>
          ))}
          {unchanged.length > 0 && (
            <li className="text-muted-foreground">Unchanged: {unchanged.join(", ")}</li>
          )}
        </ul>
      )}
      {rewritable ? null : sameText ? (
        <p className="text-muted-foreground">The instructions are unchanged.</p>
      ) : (
        <TextLineDiff
          before={current.prompt}
          after={review.instructions}
          testId="scheduled-task-change-diff"
        />
      )}
      <Instructions {...instructions} folded={rewritable} />
    </div>
  );
}

/** The full instructions on demand, below their first lines when *folded*. */
function Instructions({
  text,
  open,
  onOpenChange,
  folded,
}: InstructionsProps & { folded: boolean }) {
  return (
    <Collapsible
      open={open}
      onOpenChange={onOpenChange}
      className="group flex flex-col gap-1 text-sm"
    >
      {folded && !open && (
        // Padding outside the clamp, so the cut-off fourth line can't show through it.
        <div className={INSTRUCTIONS_BOX}>
          <pre
            className={`line-clamp-3 ${INSTRUCTIONS_TEXT}`}
            data-testid="scheduled-task-instructions-start"
          >
            {text}
          </pre>
        </div>
      )}
      <CollapsibleTrigger className="flex w-fit cursor-pointer items-center gap-1 text-muted-foreground hover:text-foreground">
        <ChevronRightIcon className="size-3 transition-transform group-data-[state=open]:rotate-90" />
        Show full instructions
      </CollapsibleTrigger>
      <CollapsibleContent>
        <pre className={`max-h-64 overflow-y-auto ${INSTRUCTIONS_BOX} ${INSTRUCTIONS_TEXT}`}>
          {text}
        </pre>
      </CollapsibleContent>
    </Collapsible>
  );
}
