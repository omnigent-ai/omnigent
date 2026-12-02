import "fake-indexeddb/auto";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  loadAttachments,
  resetStoredAttachments,
  SAVED_ATTACHMENTS_TTL_MS,
  saveAttachments,
  savedAttachmentsSettled,
} from "./storedAttachments";

const screenshot = () => new File(["png-bytes"], "screenshot.png", { type: "image/png" });
const notes = () => new File(["notes"], "notes.txt", { type: "text/plain", lastModified: 7 });

/** The module as a newly loaded page sees it: nothing in memory, the same IndexedDB. */
async function nextPage() {
  vi.resetModules();
  return import("./storedAttachments");
}

describe("stored attachments", () => {
  afterEach(async () => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    await resetStoredAttachments();
  });

  it("brings saved files back to the next page", async () => {
    const [id] = saveAttachments([notes()]);
    await savedAttachmentsSettled();

    const page = await nextPage();
    const loaded = await page.loadAttachments([id!, "never-saved"]);

    expect([...loaded!.keys()]).toEqual([id]);
    const file = loaded!.get(id!)!;
    expect([file.name, file.type, file.lastModified, await file.text()]).toEqual([
      "notes.txt",
      "text/plain",
      7,
      "notes",
    ]);
  });

  it("gives a file one id however many records save it, including after a reload", async () => {
    const file = screenshot();
    const [id] = saveAttachments([file]);
    expect(saveAttachments([file, notes()])[0]).toBe(id);
    await savedAttachmentsSettled();

    const page = await nextPage();
    const restored = (await page.loadAttachments([id!]))!.get(id!)!;
    expect(page.saveAttachments([restored])).toEqual([id]);
  });

  it("doesn't let a load overtake the save before it", async () => {
    const ids = saveAttachments([screenshot()]);
    const loaded = await loadAttachments(ids);
    expect(loaded!.get(ids[0]!)?.name).toBe("screenshot.png");
  });

  it("saves files again after a save that failed", async () => {
    const file = screenshot();
    vi.stubGlobal("indexedDB", undefined);
    const [failedId] = saveAttachments([file]);
    await savedAttachmentsSettled();
    vi.unstubAllGlobals();

    const [id] = saveAttachments([file]);
    await savedAttachmentsSettled();

    expect(id).not.toBe(failedId);
    expect((await (await nextPage()).loadAttachments([id!]))!.get(id!)?.name).toBe(
      "screenshot.png",
    );
  });

  it("deletes files no page has used for a day, but not those a page holds", async () => {
    const [kept, held, expired] = saveAttachments([screenshot(), notes(), notes()]);
    await savedAttachmentsSettled();

    // A day on, another page loads one file and holds another its records name.
    const later = Date.now() + SAVED_ATTACHMENTS_TTL_MS + 60_000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    const page = await nextPage();
    page.holdAttachments([held!]);
    expect([...(await page.loadAttachments([kept!]))!.keys()]).toEqual([kept]);

    const next = await nextPage();
    const loaded = await next.loadAttachments([kept!, held!, expired!]);
    expect([...loaded!.keys()].sort()).toEqual([kept, held].sort());
  });

  it("deletes expired files when a page opens storage with nothing to load", async () => {
    const [id] = saveAttachments([screenshot()]);
    await savedAttachmentsSettled();

    vi.spyOn(Date, "now").mockReturnValue(Date.now() + SAVED_ATTACHMENTS_TTL_MS + 60_000);
    const page = await nextPage();
    page.pruneSavedAttachments();
    await page.savedAttachmentsSettled();

    expect(await (await nextPage()).loadAttachments([id!])).toEqual(new Map());
  });

  it("loads nothing, without failing, where IndexedDB is unavailable", async () => {
    vi.stubGlobal("indexedDB", undefined);
    const page = await nextPage();
    const ids = page.saveAttachments([screenshot()]);
    await page.savedAttachmentsSettled();
    expect(await page.loadAttachments(ids)).toBeNull();
    expect(await page.loadAttachments([])).toEqual(new Map());
  });
});
