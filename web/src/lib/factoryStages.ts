// A Factory project's end stages: the stages that finish a ticket, each done or cancelled.
// Servers that predate end stages report no outcome and end tickets in the last stage.

import { formatTicketCount, type FactoryStage, type StageOutcome } from "./factoryApi";

/** Whether the server reports outcomes, so the project can have several end stages. */
export function supportsOutcomes(stages: readonly FactoryStage[]): boolean {
  return stages.some((stage) => stage.outcome !== undefined);
}

/** Whether *stage* finishes a ticket. Without any `is_complete`, only the last stage does. */
export function isEndStage(
  stages: readonly FactoryStage[],
  stage: FactoryStage | undefined,
): boolean {
  if (stage === undefined) return false;
  if (stages.some((candidate) => candidate.is_complete !== undefined)) {
    return stage.is_complete === true;
  }
  return stages.at(-1)?.id === stage.id;
}

export function endStages(stages: readonly FactoryStage[]): FactoryStage[] {
  return stages.filter((stage) => isEndStage(stages, stage));
}

export function activeStages(stages: readonly FactoryStage[]): FactoryStage[] {
  return stages.filter((stage) => !isEndStage(stages, stage));
}

/** An end stage's outcome, done unless the server says cancelled; `null` for an active stage. */
export function stageOutcome(
  stages: readonly FactoryStage[],
  stage: FactoryStage | undefined,
): StageOutcome | null {
  if (!isEndStage(stages, stage)) return null;
  return stage?.outcome === "cancelled" ? "cancelled" : "done";
}

/**
 * Finished's total and label from end *stages*' *counts*, as in "100+ Merged, 1 Cancelled". The
 * total waits until every end stage is counted, and a stage not yet counted shows its name.
 */
export function finishedSummary(
  stages: readonly FactoryStage[],
  counts: ReadonlyMap<string, { count: number; more: boolean }>,
): { total: string | undefined; label: string } {
  const known = stages.map((stage) => counts.get(stage.id));
  const total = known.every((count) => count !== undefined)
    ? formatTicketCount({
        count: known.reduce((sum, count) => sum + (count?.count ?? 0), 0),
        more: known.some((count) => count?.more),
      })
    : undefined;
  const label = stages
    .map((stage, index) => {
      const count = known[index];
      return count ? `${formatTicketCount(count)} ${stage.name}` : stage.name;
    })
    .join(", ");
  return { total, label };
}
