import { describe, expect, it } from "vitest";

import { FIXTURE_INSTANCE_ID, mutationItem } from "@/a2ui/testFixtures";

import { A2uiSurfaceIndex } from "./a2uiSurfaceIndex";

const update = (revision: number, value: string) =>
  mutationItem({
    revision,
    messages: [{ version: "1.0", updateDataModel: { surfaceId: "booking", path: "/note", value } }],
  });

describe("A2uiSurfaceIndex", () => {
  it("applies contiguous revisions through the highest one", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1 }));
    index.add(update(2, "a"));

    expect(index.record(FIXTURE_INSTANCE_ID)?.appliedThrough).toBe(2);
    expect(index.missingBefore(FIXTURE_INSTANCE_ID)).toBeNull();
  });

  it("stops at a gap and reports the lowest missing revision", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1 }));
    index.add(update(3, "c"));

    expect(index.record(FIXTURE_INSTANCE_ID)?.appliedThrough).toBe(1);
    expect(index.missingBefore(FIXTURE_INSTANCE_ID)).toBe(2);
    expect(index.pendingBatches(FIXTURE_INSTANCE_ID, 1)).toEqual({ batches: [], through: 1 });
  });

  it("reports trailing revisions a newer known revision says are missing", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1 }));

    expect(index.missingBefore(FIXTURE_INSTANCE_ID, 3)).toBe(2);
    expect(index.missingBefore(FIXTURE_INSTANCE_ID, 1)).toBeNull();
  });

  it("fills the gap when the missing revision arrives late", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1 }));
    index.add(update(3, "c"));
    index.add(update(2, "b"));

    expect(index.record(FIXTURE_INSTANCE_ID)?.appliedThrough).toBe(3);
    expect(index.pendingBatches(FIXTURE_INSTANCE_ID, 1)).toEqual({
      batches: [update(2, "b").messages, update(3, "c").messages],
      through: 3,
    });
  });

  it("returns only revisions after the one already applied", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1 }));
    index.add(update(2, "b"));

    expect(index.pendingBatches(FIXTURE_INSTANCE_ID, 2)).toEqual({ batches: [], through: 2 });
    expect(index.pendingBatches(FIXTURE_INSTANCE_ID, 0).batches).toEqual([
      mutationItem({ revision: 1 }).messages,
      update(2, "b").messages,
    ]);
  });

  it("ignores a duplicate revision", () => {
    const index = new A2uiSurfaceIndex();
    const first = mutationItem({ revision: 1 });
    index.add(first);
    index.add(mutationItem({ revision: 1, id: "item_dup", messages: [] }));

    const record = index.record(FIXTURE_INSTANCE_ID);
    expect(record?.revisions.size).toBe(1);
    expect(record?.revisions.get(1)).toBe(first);
  });

  it("marks the surface closed from a close item", () => {
    const index = new A2uiSurfaceIndex();
    index.add(mutationItem({ revision: 1 }));
    expect(index.record(FIXTURE_INSTANCE_ID)?.closed).toBe(false);

    index.add(mutationItem({ revision: 2, closed: true, messages: [] }));
    expect(index.record(FIXTURE_INSTANCE_ID)?.closed).toBe(true);
  });

  it("holds revisions that arrive before revision 1, then applies them", () => {
    const index = new A2uiSurfaceIndex();
    index.add(update(2, "b"));
    expect(index.missingBefore(FIXTURE_INSTANCE_ID)).toBe(1);

    index.add(mutationItem({ revision: 1, id: "item_anchor" }));
    const record = index.record(FIXTURE_INSTANCE_ID);
    expect(record).toMatchObject({
      producer: { kind: "tool", name: "my-agent" },
      interactive: true,
      appliedThrough: 2,
    });
  });

  it("knows nothing about an unseen instance", () => {
    const index = new A2uiSurfaceIndex();
    expect(index.record("missing")).toBeUndefined();
    expect(index.missingBefore("missing")).toBeNull();
    expect(index.pendingBatches("missing", 0)).toEqual({ batches: [], through: 0 });
  });
});
