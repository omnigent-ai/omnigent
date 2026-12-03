// A one-time note on the Summary when a project finishes its 10th, 100th or 250th
// ticket. The count adds up the done lanes' queries, which the board already runs, and
// the dismissal lives in this browser: no extra server work.

import { XIcon } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { OttoIcon } from "@/components/icons/OttoIcon";
import { Button } from "@/components/ui/button";
import { isCancelledStage, type TicketStage } from "@/lib/projectTicketsApi";
import { usePlayfulTouches } from "@/lib/playfulTouchesPreferences";
import { useTickets, useTicketStages } from "./useProjectTickets";

export const MILESTONES = [10, 100, 250] as const;

const seenKey = (projectId: string) => `omnigent:milestone-seen:${projectId}`;

/** The highest milestone reached that hasn't been dismissed yet, or null. */
export function milestoneToShow(finished: number | null, seen: number): number | null {
  if (finished === null) return null;
  const reached = MILESTONES.filter((milestone) => finished >= milestone).at(-1);
  return reached !== undefined && reached > seen ? reached : null;
}

/** The lanes whose tickets count toward milestones: every done end stage. */
export function milestoneStages(stages: TicketStage[] | undefined): TicketStage[] {
  // Cancelled tickets are finished but not delivered, so they don't count.
  return (stages ?? []).filter((stage) => stage.is_complete && !isCancelledStage(stage));
}

/** The done lanes' combined total, or null until every one of them has reported one. */
export function finishedTotal(
  stages: readonly TicketStage[],
  totals: Readonly<Record<string, number | null>>,
): number | null {
  if (stages.length === 0) return null;
  let sum = 0;
  for (const stage of stages) {
    const total = totals[stage.id];
    if (typeof total !== "number") return null;
    sum += total;
  }
  return sum;
}

/** Reports one done lane's server total, from the query the board already runs. */
function DoneLaneTotal({
  projectId,
  stageId,
  onTotal,
}: {
  projectId: string;
  stageId: string;
  onTotal: (stageId: string, total: number | null) => void;
}) {
  const lane = useTickets(projectId, stageId);
  // The server's lane total; null on servers that only report what has loaded.
  const total = lane.data?.pages[0]?.total ?? null;
  useEffect(() => onTotal(stageId, total), [onTotal, stageId, total]);
  return null;
}

function readSeen(projectId: string): number {
  try {
    return Number(window.localStorage.getItem(seenKey(projectId))) || 0;
  } catch {
    return 0;
  }
}

export function ProjectMilestoneNote({ projectId }: { projectId: string }) {
  const playful = usePlayfulTouches();
  const stages = useTicketStages(projectId);
  const done = milestoneStages(stages.data?.stages);
  const [totals, setTotals] = useState<Record<string, number | null>>({});
  const reportTotal = useCallback(
    (stageId: string, total: number | null) =>
      setTotals((current) =>
        current[stageId] === total ? current : { ...current, [stageId]: total },
      ),
    [],
  );
  const [seen, setSeen] = useState(() => readSeen(projectId));
  const finished = finishedTotal(done, totals);
  const milestone = playful ? milestoneToShow(finished, seen) : null;
  const lanes = done.map((stage) => (
    <DoneLaneTotal key={stage.id} projectId={projectId} stageId={stage.id} onTotal={reportTotal} />
  ));
  if (milestone === null) return lanes;
  const dismiss = () => {
    try {
      window.localStorage.setItem(seenKey(projectId), String(milestone));
    } catch {
      // Storage unavailable: hidden until the next load.
    }
    setSeen(milestone);
  };
  return (
    <>
      {lanes}
      <div
        role="status"
        data-testid="project-milestone-note"
        className="flex items-center gap-3 rounded-xl border border-pink-300/60 bg-gradient-to-r from-pink-50 to-orange-50/60 px-3 py-2.5 dark:border-pink-400/30 dark:from-pink-500/10 dark:to-orange-400/5"
      >
        <OttoIcon className="otto-wiggle size-9 shrink-0" />
        <div className="min-w-0 flex-1">
          <p className="font-semibold">Your factory has finished {milestone} tickets</p>
          <p className="text-sm text-muted-foreground">A small milestone, from Otto.</p>
        </div>
        <Button
          variant="ghost"
          size="icon"
          aria-label="Dismiss milestone"
          className="size-7 shrink-0 rounded-full text-muted-foreground"
          onClick={dismiss}
        >
          <XIcon className="size-4" />
        </Button>
      </div>
    </>
  );
}
