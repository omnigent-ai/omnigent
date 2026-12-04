// @vitest-environment node
import { describe, expect, it } from "vitest";
import type { FactoryStage } from "@/lib/factoryApi";
import {
  ACTIVE_GROUP,
  END_GROUP,
  addStage,
  editedStages,
  moveStage,
  restoreStage,
  stageEdit,
  stageProblem,
  type EditedStage,
} from "./factoryStageEdit";

const SEVERAL: FactoryStage[] = [
  { id: "open", name: "Open", is_complete: false, outcome: null },
  { id: "review", name: "Review", is_complete: false, outcome: null },
  { id: "merged", name: "Merged", is_complete: true, outcome: "done" },
  { id: "dropped", name: "Dropped", is_complete: true, outcome: "cancelled" },
];
const OLDER: FactoryStage[] = [
  { id: "open", name: "Open", is_complete: false },
  { id: "review", name: "Review", is_complete: false },
  { id: "done", name: "Done", is_complete: true },
];

const shape = (rows: EditedStage[]) =>
  rows.map((stage) => `${stage.id}${stage.isEnd ? `:${stage.outcome}` : ""}`);

function row(id: string, isEnd = false): EditedStage {
  return { id, name: id, instructions: "", isEnd, outcome: "done" };
}

describe("the stage editor's rows", () => {
  it("move between groups where they meet, or take a row's place and group", () => {
    const rows = editedStages(SEVERAL);
    expect(shape(rows)).toEqual(["open", "review", "merged:done", "dropped:cancelled"]);
    expect(shape(moveStage(rows, "review", END_GROUP, true))).toEqual([
      "open",
      "review:done",
      "merged:done",
      "dropped:cancelled",
    ]);
    expect(shape(moveStage(rows, "dropped", ACTIVE_GROUP, true))).toEqual([
      "open",
      "review",
      "dropped",
      "merged:done",
    ]);
    // Dropped on an end stage, an active one takes its place and becomes an end stage.
    expect(shape(moveStage(rows, "open", "merged", true))).toEqual([
      "review",
      "merged:done",
      "open:done",
      "dropped:cancelled",
    ]);
    // Without outcomes there's one list, and groups take nothing.
    const older = editedStages(OLDER);
    expect(shape(moveStage(older, "open", "review", false))).toEqual([
      "review",
      "open",
      "done:done",
    ]);
    expect(moveStage(older, "open", END_GROUP, false)).toBe(older);
  });

  it("come back where they were, and new ones go before the end stages", () => {
    const rows = editedStages(SEVERAL).filter((stage) => stage.id !== "review");
    const review = editedStages(SEVERAL)[1];
    expect(shape(restoreStage(rows, review, SEVERAL, true))[1]).toBe("review");
    expect(shape(addStage(rows, row("qa"), true))).toEqual([
      "open",
      "qa",
      "merged:done",
      "dropped:cancelled",
    ]);
    // An older server ends tickets in the last stage, so it stays last.
    const older = editedStages(OLDER).filter((stage) => stage.id !== "review");
    const restored = restoreStage(older, editedStages(OLDER)[1], OLDER, false);
    expect(restored.map((stage) => stage.id)).toEqual(["open", "review", "done"]);
    expect(addStage(older, row("qa"), false).map((stage) => stage.id)).toEqual([
      "open",
      "qa",
      "done",
    ]);
    // A middle stage restored after the last one went stays before the current last one.
    const four: FactoryStage[] = [...OLDER.slice(0, 2), { id: "qa", name: "QA" }, OLDER[2]];
    const left = editedStages(four).filter((stage) => !["qa", "done"].includes(stage.id));
    const qa = editedStages(four)[2];
    const qaBack = restoreStage(left, qa, four, false);
    expect(qaBack.map((stage) => stage.id)).toEqual(["open", "qa", "review"]);
    // Undoing the last one too brings back the original order.
    const doneBack = restoreStage(qaBack, editedStages(four)[3], four, false);
    expect(doneBack.map((stage) => stage.id)).toEqual(["open", "review", "qa", "done"]);
    // The last stage removed and restored after an addition is last again.
    const withoutLast = editedStages(OLDER).filter((stage) => stage.id !== "done");
    const added = addStage(withoutLast, row("qa"), false);
    const done = editedStages(OLDER)[2];
    expect(restoreStage(added, done, OLDER, false).map((stage) => stage.id)).toEqual([
      "open",
      "qa",
      "review",
      "done",
    ]);
  });

  it("need names, unique ignoring case, and both kinds of stage", () => {
    expect(stageProblem([row("a"), row("b", true)])).toBeNull();
    expect(stageProblem([{ ...row("a"), name: " " }, row("b", true)])).toBe(
      "Give every stage a name.",
    );
    expect(
      stageProblem([
        { ...row("a"), name: "Review " },
        { ...row("b", true), name: "REVIEW" },
      ]),
    ).toBe("Stage names must be unique.");
    // Names only the server's comparison tells apart, or joins, are left to it.
    const named = (a: string, b: string) =>
      stageProblem([
        { ...row("a"), name: a },
        { ...row("b", true), name: b },
      ]);
    expect(named("Fix", "Fıx")).toBeNull();
    expect(named("Straße", "STRASSE")).toBeNull();
    expect(stageProblem([row("a"), row("b")])).toBe("Keep at least one end stage.");
    expect(stageProblem([row("b", true)])).toBe(
      "Keep at least one stage before the end stages: tickets start in the first.",
    );
  });
});

describe("the stage edit", () => {
  it("sends both completion fields for every stage to a server that reports outcomes", () => {
    const rows = moveStage(editedStages(SEVERAL), "merged", ACTIVE_GROUP, true);
    const edit = stageEdit(rows, [], {}, true);
    expect(edit.stages.map(({ id, is_complete, outcome }) => [id, is_complete, outcome])).toEqual([
      ["open", false, null],
      ["review", false, null],
      ["merged", false, null],
      ["dropped", true, "cancelled"],
    ]);
  });

  it("leaves them out for an older server, and moves only to remaining stages", () => {
    const rows = editedStages(OLDER).filter((stage) => stage.id !== "review");
    const edit = stageEdit(rows, [OLDER[1]], { review: "open", gone: "open" }, false);
    expect(edit.stages).toEqual([
      { id: "open", name: "Open", instructions: "" },
      { id: "done", name: "Done", instructions: "" },
    ]);
    expect(edit.moves).toEqual({ review: "open" });
    expect(stageEdit(rows, [OLDER[1]], { review: "review" }, false).moves).toEqual({});
  });
});
