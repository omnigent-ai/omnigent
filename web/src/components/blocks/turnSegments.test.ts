import { describe, expect, it, vi } from "vitest";
import type { RenderItem } from "@/lib/renderItems";
import {
  backReferencedWork,
  foldNoticeRuns,
  pointsBackward,
  type TaskMarkerItem,
  type TurnSegment,
} from "./turnSegments";

function notice(itemId: string): TaskMarkerItem {
  return { kind: "subagent_activity", itemId, data: {} };
}

function work(itemId: string): RenderItem {
  return { kind: "native_tool", itemId, toolType: "command", label: "Read module", data: {} };
}

function text(itemId: string): RenderItem {
  return { kind: "text", itemId, text: "Checking the result.", final: true };
}

function run(
  kind: "work" | "text",
  startIndex: number,
  ...items: RenderItem[]
): Extract<TurnSegment, { items: RenderItem[] }> {
  return { kind, items, startIndex };
}

function marker(index: number): TurnSegment {
  return { kind: "marker", item: notice(`marker-${index}`), index };
}

function taskStretches(count: number): TurnSegment[] {
  const segments: TurnSegment[] = [];
  for (let index = 0; index < count; index++) {
    const start = index * 5;
    segments.push(
      marker(start),
      run("work", start + 1, work(`work-${index}`)),
      run("text", start + 2, text(`progress-${index}`)),
      run("work", start + 3, notice(`notice-${index}`)),
      run("text", start + 4, text(`answer-${index}`)),
    );
  }
  return segments;
}

describe("foldNoticeRuns", () => {
  it("retains ordinary segments and item arrays by reference", () => {
    const first = run("work", 0, work("work"));
    const segments = [first, run("text", 1, text("answer")), marker(2)];
    const items = first.items;
    const folded = foldNoticeRuns(segments);
    expect(folded).toEqual(segments);
    folded.forEach((segment, index) => expect(segment).toBe(segments[index]));
    expect(first.items).toBe(items);
    expect(foldNoticeRuns([])).toEqual([]);
  });

  it("prefers the nearest earlier work over later work, retaining narration and exempt cards", () => {
    const first = run("work", 0, work("first"));
    const second = run("work", 2, work("second"));
    const later = run("work", 7, work("later"));
    const narration = run("text", 3, text("progress"));
    const exempt: TurnSegment = { kind: "exempt", item: text("card"), index: 4 };
    const returned = notice("returned");
    const items = second.items;
    const folded = foldNoticeRuns([
      first,
      run("text", 1, text("opening")),
      second,
      narration,
      exempt,
      run("work", 5, returned),
      run("text", 6, text("answer")),
      later,
    ]);
    expect(folded).toHaveLength(7);
    expect(folded[2]).toBe(second);
    expect(folded[3]).toBe(narration);
    expect(folded[4]).toBe(exempt);
    expect(first.items.map((item) => item.itemId)).toEqual(["first"]);
    expect(second.items).toBe(items);
    expect(second.items).toEqual([work("second"), returned]);
    expect(later.items.map((item) => item.itemId)).toEqual(["later"]);
  });

  it("prepends whole leading runs in reverse run order, but preserves order within each run", () => {
    const first = [notice("a"), notice("b")];
    const second = [notice("c"), notice("d")];
    const target = run("work", 6, work("target"), notice("inside"));
    const items = target.items;
    const narration = run("text", 2, text("progress"));
    const folded = foldNoticeRuns([
      run("work", 0, ...first),
      narration,
      run("work", 3, ...second),
      run("text", 5, text("more-progress")),
      target,
    ]);
    expect(folded).toHaveLength(3);
    expect(folded[0]).toBe(narration);
    expect(folded[2]).toBe(target);
    expect(target.items).toBe(items);
    expect(target.items.map((item) => item.itemId)).toEqual([
      "c",
      "d",
      "a",
      "b",
      "target",
      "inside",
    ]);
  });

  it("keeps notices without work visible at their original item indices", () => {
    const first = notice("first");
    const second = notice("second");
    const narration = run("text", 12, text("answer"));
    expect(foldNoticeRuns([run("work", 10, first, second), narration, run("work", 13)])).toEqual([
      { kind: "exempt", item: first, index: 10 },
      { kind: "exempt", item: second, index: 11 },
      narration,
    ]);
  });

  it("never moves a notice across a task marker in either direction", () => {
    const first = run("work", 0, work("first"));
    const middle = notice("middle");
    const leading = notice("leading");
    const last = run("work", 5, work("last"));
    const firstMarker = marker(1);
    const secondMarker = marker(3);
    expect(
      foldNoticeRuns([
        first,
        firstMarker,
        run("work", 2, middle),
        secondMarker,
        run("work", 4, leading),
        last,
      ]),
    ).toEqual([first, firstMarker, { kind: "exempt", item: middle, index: 2 }, secondMarker, last]);
    expect(first.items.map((item) => item.itemId)).toEqual(["first"]);
    expect(last.items.map((item) => item.itemId)).toEqual(["leading", "last"]);
  });

  it("treats a run containing both notices and other items as real work", () => {
    const mixed = run("work", 0, notice("inside"), work("tool"));
    const returned = notice("returned");
    expect(foldNoticeRuns([mixed, run("work", 2, returned)])).toEqual([mixed]);
    expect(mixed.items.map((item) => item.itemId)).toEqual(["inside", "tool", "returned"]);
  });

  it.each([256, 1024])(
    "selects notice targets with linear work across %i task stretches",
    (count) => {
      let visits = 0;
      const segments = taskStretches(count).map(
        (segment) =>
          new Proxy(segment, {
            get(target, key, receiver) {
              if (key === "kind") visits++;
              return Reflect.get(target, key, receiver);
            },
          }),
      );
      // Include candidate visits inside filter, even when its array was built internally.
      const originalFilter = Array.prototype.filter;
      const filter = vi.spyOn(Array.prototype, "filter").mockImplementation(function (
        this: unknown[],
        predicate,
        thisArg,
      ) {
        return originalFilter.call(this, (value, index, values) => {
          visits++;
          return predicate.call(thisArg, value, index, values);
        });
      });
      let folded: TurnSegment[];
      try {
        folded = foldNoticeRuns(segments);
      } finally {
        filter.mockRestore();
      }
      const selectionVisits = visits;
      expect(folded).toHaveLength(count * 4);
      expect(selectionVisits).toBeLessThanOrEqual(segments.length * 16);
    },
  );

  it.each([128, 512])("moves only linear item slots for %i leading notice runs", (count) => {
    let slots = 0;
    const isIndex = (key: string | symbol) => typeof key === "string" && /^\d+$/.test(key);
    const items = new Proxy([work("target")], {
      get(target, key, receiver) {
        if (isIndex(key)) slots++;
        return Reflect.get(target, key, receiver);
      },
      set(target, key, value, receiver) {
        if (isIndex(key)) slots++;
        return Reflect.set(target, key, value, receiver);
      },
    });
    const segments: TurnSegment[] = [];
    for (let index = 0; index < count; index++) {
      segments.push(
        run("work", index * 2, notice(`notice-${index}`)),
        run("text", index * 2 + 1, text(`progress-${index}`)),
      );
    }
    const target = run("work", count * 2);
    target.items = items;
    segments.push(target);
    foldNoticeRuns(segments);
    const itemSlots = slots;
    expect(items).toHaveLength(count + 1);
    expect(items[0].itemId).toBe(`notice-${count - 1}`);
    expect(items[count].itemId).toBe("target");
    expect(itemSlots).toBeLessThanOrEqual((count + 1) * 8);
  });

  it("preserves every task stretch and its item order in a 50,000-segment turn", () => {
    const count = 10_000;
    const segments = taskStretches(count);
    const folded = foldNoticeRuns(segments);
    expect(folded).toHaveLength(count * 4);
    for (let index = 0; index < count; index++) {
      expect(folded[index * 4]).toBe(segments[index * 5]);
      const workRun = folded[index * 4 + 1];
      expect(workRun).toBe(segments[index * 5 + 1]);
      if (workRun.kind !== "work") throw new Error("Expected the task's original work run");
      expect(workRun.items.map((item) => item.itemId)).toEqual([
        `work-${index}`,
        `notice-${index}`,
      ]);
      expect(folded[index * 4 + 2]).toBe(segments[index * 5 + 2]);
      expect(folded[index * 4 + 3]).toBe(segments[index * 5 + 4]);
    }
  });

  it("preserves the exact order of thousands of leading notices and work items", () => {
    const count = 8192;
    const segments: TurnSegment[] = [];
    for (let index = 0; index < count; index++) {
      segments.push(
        run("work", index * 2, notice(`notice-${index}`)),
        run("text", index * 2 + 1, text(`progress-${index}`)),
      );
    }
    const target = run(
      "work",
      count * 2,
      ...Array.from({ length: count }, (_, index) => work(`work-${index}`)),
    );
    segments.push(target);
    const items = target.items;
    expect(foldNoticeRuns(segments)).toHaveLength(count + 1);
    expect(target.items).toBe(items);
    expect(items.map((item) => item.itemId)).toEqual([
      ...Array.from({ length: count }, (_, index) => `notice-${count - index - 1}`),
      ...Array.from({ length: count }, (_, index) => `work-${index}`),
    ]);
  });
});

describe("pointsBackward", () => {
  it.each([
    "Scroll up for the full report.",
    "See above.",
    "I printed it above.",
    "The output is above.",
    "Above is the full report.",
    "The log shown above the summary has the details.",
    "The test output above shows the failure.",
    "Here you go\n\nAbove is the full log.",
  ])("matches a pointer back to earlier output: %s", (message) => {
    expect(pointsBackward(message)).toBe(true);
  });

  it.each([
    "CPU usage stayed above 90% during the run.",
    "Latency is above the threshold.",
    "Latency was above-average today.",
    "Above all, the build is green.",
    "Error logs above 1GB were rotated.",
    "Results above the baseline were flagged.",
    "The results are above expectations.",
    "Results above average were flagged.",
    "The table above lists each step.",
    "CPU usage stayed well above.",
    "Requires Python 3.10 and above.",
    "Set the threshold to 90% or above.",
    "Is it above?",
    "Latency was above, then dropped.",
    "CPU usage was shown above 90%.",
    "Items listed above $100 were dropped.",
    "Latency posted above the SLA.",
    "I fixed scrolling up in the chat view.",
    "Latency is above.",
    "Temperatures are above.",
    "CPU stayed at or climbed above.",
    "Memory spiked above, then recovered.",
  ])("ignores a comparison or a pointer within the message: %s", (message) => {
    expect(pointsBackward(message)).toBe(false);
  });

  it("checks long blank runs in linear time", () => {
    const blankRun = "\n".repeat(100_000);
    const start = performance.now();
    expect(pointsBackward(`Report:${blankRun}x`)).toBe(false);
    expect(pointsBackward(`Report.${" \n".repeat(50_000)}x`)).toBe(false);
    expect(pointsBackward(`Report:${blankRun}Above is the full log.`)).toBe(true);
    expect(performance.now() - start).toBeLessThan(1000);
  });
});

describe("backReferencedWork", () => {
  const pointer = (itemId: string, final = true): RenderItem => ({
    kind: "text",
    itemId,
    text: "The output is above.",
    final,
  });

  it("finds the nearest earlier work past cards and task markers", () => {
    const earlier = run("work", 0, work("first"));
    const nearest = run("work", 2, work("second"));
    const segments: TurnSegment[] = [
      earlier,
      run("text", 1, text("progress")),
      nearest,
      { kind: "exempt", item: work("card"), index: 3 },
      marker(4),
      run("text", 5, pointer("answer")),
    ];
    expect([...backReferencedWork(segments)]).toEqual([nearest]);
  });

  it("stops at a visible message between the work and the pointer", () => {
    const segments: TurnSegment[] = [
      run("work", 0, work("first")),
      run("text", 1, text("summary")),
      { kind: "exempt", item: work("card"), index: 2 },
      run("text", 3, pointer("answer")),
    ];
    expect(backReferencedWork(segments).size).toBe(0);
  });

  const blank: RenderItem = { kind: "text", itemId: "blank", text: " ", final: true };
  it.each([
    ["an unfinished pointer", [pointer("streaming", false)], false],
    ["a pointer after another message in its run", [text("summary"), pointer("answer")], false],
    ["a pointer after a blank message", [blank, pointer("answer")], true],
  ])("checks whether to open the run before %s", (_case, messages, selected) => {
    const first = run("work", 0, work("first"));
    expect(backReferencedWork([first, run("text", 1, ...messages)]).has(first)).toBe(selected);
  });
});
