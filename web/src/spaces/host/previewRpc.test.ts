import { describe, expect, it } from "vitest";

import { createPreviewRpc } from "./previewRpc";

const NOW = () => "2026-12-06T00:00:00.000Z";

describe("the template preview's data", () => {
  it("starts with the records it is seeded with, and keeps writes in memory", async () => {
    const rpc = createPreviewRpc(NOW, {
      lessons: [{ id: "lesson-1", value: { title: "Sample lesson" } }],
    });

    const listed = (await rpc("data.v1.list", { collection: "lessons" })) as {
      items: { id: string; value: unknown }[];
    };
    expect(listed.items).toEqual([
      expect.objectContaining({ id: "lesson-1", value: { title: "Sample lesson" } }),
    ]);

    await rpc("data.v1.create", { collection: "lessons", value: { title: "Mine" } });
    const after = (await rpc("data.v1.list", { collection: "lessons" })) as {
      items: unknown[];
    };
    expect(after.items).toHaveLength(2);
  });

  it("generates an ID for a new record that no seeded record already holds", async () => {
    const rpc = createPreviewRpc(NOW, {
      lessons: [{ id: "preview-1", value: { title: "Sample lesson" } }],
    });

    const created = (await rpc("data.v1.create", {
      collection: "lessons",
      value: { title: "Mine" },
    })) as { id: string };

    expect(created.id).not.toBe("preview-1");
  });

  it("starts empty in a collection it is not seeded with", async () => {
    const rpc = createPreviewRpc(NOW, { lessons: [{ id: "lesson-1", value: {} }] });

    expect(await rpc("data.v1.list", { collection: "notes" })).toEqual({
      items: [],
      next_cursor: null,
    });
  });

  it("does not let a caller's later change reach the seeded records", async () => {
    const seed = { lessons: [{ id: "lesson-1", value: { title: "Sample lesson" } }] };
    const rpc = createPreviewRpc(NOW, seed);

    seed.lessons[0].value.title = "Changed by the caller";
    const read = (await rpc("data.v1.get", { collection: "lessons", id: "lesson-1" })) as {
      value: { title: string };
    };
    expect(read.value.title).toBe("Sample lesson");
  });
});
