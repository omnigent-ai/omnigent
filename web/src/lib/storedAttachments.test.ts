import "fake-indexeddb/auto";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  forgetAttachments,
  loadAttachments,
  resetStoredAttachments,
  SAVED_ATTACHMENTS_TTL_MS,
  saveAttachments,
  savedAttachmentsSettled,
} from "./storedAttachments";

const screenshot = () => new File(["png bytes"], "screenshot.png", { type: "image/png" });

async function contents(files: File[] | undefined) {
  return Promise.all((files ?? []).map(async (file) => [file.name, file.type, await file.text()]));
}

describe("stored attachments", () => {
  afterEach(async () => {
    vi.restoreAllMocks();
    await resetStoredAttachments();
  });

  it("brings saved files back to the next page and deletes them when forgotten", async () => {
    saveAttachments("send:one", [screenshot()]);
    await savedAttachmentsSettled();

    vi.resetModules();
    const nextPage = await import("./storedAttachments");
    const loaded = await nextPage.loadAttachments(["send:one", "send:other"]);
    expect([...loaded.keys()]).toEqual(["send:one"]);
    expect(await contents(loaded.get("send:one"))).toEqual([
      ["screenshot.png", "image/png", "png bytes"],
    ]);

    nextPage.forgetAttachments("send:one");
    expect(await nextPage.loadAttachments(["send:one"])).toEqual(new Map());
  });

  it("doesn't let a delete overtake the save before it", async () => {
    saveAttachments("draft:a", [screenshot()]);
    forgetAttachments("draft:a");
    const replacement = new File(["text"], "notes.txt", { type: "text/plain" });
    saveAttachments("draft:b", [screenshot()]);
    forgetAttachments("draft:b");
    saveAttachments("draft:b", [replacement]);

    const loaded = await loadAttachments(["draft:a", "draft:b"]);
    expect([...loaded.keys()]).toEqual(["draft:b"]);
    expect(await contents(loaded.get("draft:b"))).toEqual([["notes.txt", "text/plain", "text"]]);
  });

  it("deletes files saved more than a day ago", async () => {
    const savedAt = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(savedAt);
    saveAttachments("send:old", [screenshot()]);
    await savedAttachmentsSettled();

    vi.spyOn(Date, "now").mockReturnValue(savedAt + SAVED_ATTACHMENTS_TTL_MS + 1);
    expect(await loadAttachments(["send:fresh"])).toEqual(new Map());
    // Back within the day, the record is still gone: the load deleted it.
    vi.spyOn(Date, "now").mockReturnValue(savedAt);
    expect(await loadAttachments(["send:old"])).toEqual(new Map());
  });

  it("loads nothing, without failing, where IndexedDB is unavailable", async () => {
    vi.resetModules();
    vi.stubGlobal("indexedDB", undefined);
    try {
      const page = await import("./storedAttachments");
      page.saveAttachments("send:one", [screenshot()]);
      await page.savedAttachmentsSettled();
      expect(await page.loadAttachments(["send:one"])).toEqual(new Map());
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
