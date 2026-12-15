// The stage editor's working copy of a project's stages, and the edit it sends.

import type { FactoryStage, StageEdit, StageOutcome } from "@/lib/factoryApi";
import { isEndStage } from "@/lib/factoryStages";

/** One row of the stage editor. */
export interface EditedStage {
  id: string;
  name: string;
  instructions: string;
  color?: string | null;
  icon?: string | null;
  isEnd: boolean;
  outcome: StageOutcome;
}

/** The editor's two groups, as targets of {@link moveStage}. */
export const ACTIVE_GROUP = "group:active";
export const END_GROUP = "group:end";

/** Active stages first, then end stages, each group keeping its own order. */
export function grouped(rows: EditedStage[]): EditedStage[] {
  return [...rows.filter((row) => !row.isEnd), ...rows.filter((row) => row.isEnd)];
}

/** *stages* as editor rows, grouped; servers without outcomes end in the last stage. */
export function editedStages(stages: FactoryStage[]): EditedStage[] {
  return grouped(
    stages.map((stage) => ({
      id: stage.id,
      name: stage.name,
      instructions: stage.instructions ?? "",
      color: stage.color,
      icon: stage.icon,
      isEnd: isEndStage(stages, stage),
      outcome: stage.outcome === "cancelled" ? "cancelled" : "done",
    })),
  );
}

/**
 * *rows* with *dragged* moved onto *over*: a row, whose place and group it takes, or a
 * group, which it joins where the two groups meet. Without outcomes there's one list.
 */
export function moveStage(
  rows: EditedStage[],
  dragged: string,
  over: string,
  severalEnds: boolean,
): EditedStage[] {
  const from = rows.findIndex((row) => row.id === dragged);
  if (from < 0 || dragged === over) return rows;
  const moving = rows[from];
  const rest = rows.filter((row) => row.id !== dragged);
  if (over === ACTIVE_GROUP || over === END_GROUP) {
    if (!severalEnds) return rows;
    const moved = { ...moving, isEnd: over === END_GROUP };
    return [...rest.filter((row) => !row.isEnd), moved, ...rest.filter((row) => row.isEnd)];
  }
  const to = rows.findIndex((row) => row.id === over);
  if (to < 0) return rows;
  const target = rows[to];
  const placed = [...rest];
  placed.splice(to, 0, severalEnds ? { ...moving, isEnd: target.isEnd } : moving);
  return severalEnds ? grouped(placed) : placed;
}

/**
 * *rows* with *restored*, an original stage, back at its original place among the
 * stages that came before it. Without outcomes the last stage ends tickets, so any
 * other stage stays before the current last one. The original last stage goes back
 * last, with the other original stages back in their order and new ones in place.
 */
export function restoreStage(
  rows: EditedStage[],
  restored: EditedStage,
  original: FactoryStage[],
  severalEnds: boolean,
): EditedStage[] {
  const order = new Map(original.map((stage, index) => [stage.id, index]));
  const at = order.get(restored.id) ?? original.length;
  if (!severalEnds && at === original.length - 1) {
    // The original stages fill their own places in their original order; new ones stay.
    const known = rows.filter((row) => order.has(row.id));
    known.sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0));
    let next = 0;
    const placed = rows.map((row) => (order.has(row.id) ? known[next++] : row));
    return [...placed, restored];
  }
  const after = rows.findIndex((row) => (order.get(row.id) ?? Infinity) > at);
  let index = after < 0 ? rows.length : after;
  if (!severalEnds && rows.length > 0) index = Math.min(index, rows.length - 1);
  const placed = [...rows];
  placed.splice(index, 0, restored);
  return severalEnds ? grouped(placed) : placed;
}

/** *rows* with a new, empty stage before the end stages, or before the last stage. */
export function addStage(
  rows: EditedStage[],
  row: EditedStage,
  severalEnds: boolean,
): EditedStage[] {
  if (severalEnds) return grouped([...rows, row]);
  return rows.length === 0
    ? [row]
    : [...rows.slice(0, -1), { ...row, isEnd: false }, rows[rows.length - 1]];
}

/**
 * Why *rows* can't be saved, or `null`. Names compare ignoring case; the server's
 * stricter comparison refuses the rest, so nothing it accepts is refused here.
 */
export function stageProblem(rows: EditedStage[]): string | null {
  const names = rows.map((row) => row.name.trim().toLowerCase());
  if (names.some((name) => !name)) return "Give every stage a name.";
  if (new Set(names).size !== names.length) return "Stage names must be unique.";
  if (!rows.some((row) => row.isEnd)) return "Keep at least one end stage.";
  if (!rows.some((row) => !row.isEnd)) {
    return "Keep at least one stage before the end stages: tickets start in the first.";
  }
  return null;
}

/**
 * The edit for *rows*: each stage with both completion fields when the server reports
 * outcomes, so an end stage changes only as shown, and moves for removed stages that
 * have a remaining destination.
 */
export function stageEdit(
  rows: EditedStage[],
  removed: FactoryStage[],
  moves: Record<string, string>,
  severalEnds: boolean,
): StageEdit {
  return {
    stages: rows.map((row) => ({
      id: row.id,
      name: row.name.trim(),
      instructions: row.instructions.trim(),
      ...(row.color != null && { color: row.color }),
      ...(row.icon != null && { icon: row.icon }),
      // An older server refuses these fields and ends tickets in the last stage.
      ...(severalEnds && { is_complete: row.isEnd, outcome: row.isEnd ? row.outcome : null }),
    })),
    moves: Object.fromEntries(
      removed
        .filter((stage) => rows.some((row) => row.id === moves[stage.id]))
        .map((stage) => [stage.id, moves[stage.id]]),
    ),
  };
}
