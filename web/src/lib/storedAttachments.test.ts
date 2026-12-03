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
const HOUR_MS = 60 * 60_000;

/** The module as a newly loaded page sees it: nothing in memory, the same IndexedDB. */
async function nextPage() {
  vi.resetModules();
  return import("./storedAttachments");
}

/** Abort the transaction of the next IndexedDB put, as a full disk would. */
function abortNextPut(): void {
  const put = IDBObjectStore.prototype.put;
  vi.spyOn(IDBObjectStore.prototype, "put").mockImplementationOnce(function (
    this: IDBObjectStore,
    ...args: Parameters<IDBObjectStore["put"]>
  ) {
    const request = put.apply(this, args);
    request.addEventListener("success", () => this.transaction.abort());
    return request;
  });
}

function deleteDatabase(): Promise<void> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.deleteDatabase("omnigent-composer-files");
    request.onsuccess = () => resolve();
    request.onerror = () => reject(request.error);
    request.onblocked = () => reject(new Error("blocked by a connection left open"));
  });
}

describe("stored attachments", () => {
  afterEach(async () => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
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

  it("writes a file again, under the id records already name, a while after its save failed", async () => {
    const file = screenshot();
    abortNextPut();
    const [id] = saveAttachments([file]);
    // Another record saves the same file while the first write is still out.
    expect(saveAttachments([file])).toEqual([id]);
    await savedAttachmentsSettled();
    expect(await (await nextPage()).loadAttachments([id!])).toEqual(new Map());
    const put = vi.mocked(IDBObjectStore.prototype.put);
    const fileWrites = () =>
      put.mock.contexts.filter((store) => (store as IDBObjectStore).name === "files").length;
    const written = fileWrites();

    // A save on the next keystroke doesn't try the write again; one a minute later does.
    expect(saveAttachments([file])).toEqual([id]);
    await savedAttachmentsSettled();
    expect(fileWrites()).toBe(written);
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 61_000);
    expect(saveAttachments([file])).toEqual([id]);
    await savedAttachmentsSettled();

    expect((await (await nextPage()).loadAttachments([id!]))!.get(id!)?.name).toBe(
      "screenshot.png",
    );
  });

  it("writes a file back when another page deleted it while this page held it", async () => {
    const file = screenshot();
    const [id] = saveAttachments([file]);
    await savedAttachmentsSettled();

    // A day on, a page opened separately, with nothing of its own to load, deletes the file this
    // page hasn't used since.
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + SAVED_ATTACHMENTS_TTL_MS + 60_000);
    const other = await nextPage();
    other.pruneSavedAttachments();
    await other.savedAttachmentsSettled();
    expect(await (await nextPage()).loadAttachments([id!])).toEqual(new Map());

    // The draft holding the file is edited here, saving it again.
    expect(saveAttachments([file])).toEqual([id]);
    await savedAttachmentsSettled();

    expect((await (await nextPage()).loadAttachments([id!]))!.get(id!)?.name).toBe(
      "screenshot.png",
    );
  });

  it("deletes files no page has used for a day, but not those a page holds", async () => {
    const [kept, held, expired] = saveAttachments([screenshot(), notes(), notes()]);
    await savedAttachmentsSettled();

    // A day on, another page loads one file and its records name another.
    const later = Date.now() + SAVED_ATTACHMENTS_TTL_MS + 60_000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    const page = await nextPage();
    page.trackAttachments(() => [held!]);
    expect([...(await page.loadAttachments([kept!]))!.keys()]).toEqual([kept]);

    const next = await nextPage();
    const loaded = await next.loadAttachments([kept!, held!, expired!]);
    expect([...loaded!.keys()].sort()).toEqual([kept, held].sort());
  });

  it("keeps marking the files a page's records name while it stays open, untouched", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    const page = await nextPage();
    const [named, dropped] = page.saveAttachments([screenshot(), notes()]);
    // The page's records still name one file; the other's message has been sent.
    page.trackAttachments(() => [named!]);
    await page.savedAttachmentsSettled();

    // Two days, one re-mark every six hours.
    await vi.advanceTimersByTimeAsync(48 * HOUR_MS);
    await page.savedAttachmentsSettled();
    const other = await nextPage();
    other.pruneSavedAttachments();
    await other.savedAttachmentsSettled();

    const loaded = await (await nextPage()).loadAttachments([named!, dropped!]);
    expect([...loaded!.keys()]).toEqual([named]);
  });

  it("writes back the files a page still holds when it's shown after another page deleted them", async () => {
    const page = await nextPage();
    const file = screenshot();
    const [id] = page.saveAttachments([file]);
    page.trackAttachments(() => [id!]);
    await page.savedAttachmentsSettled();

    // The tab is suspended for over a day, its timers held back, and another page deletes the file.
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + SAVED_ATTACHMENTS_TTL_MS + 60_000);
    const other = await nextPage();
    other.pruneSavedAttachments();
    await other.savedAttachmentsSettled();
    expect(await (await nextPage()).loadAttachments([id!])).toEqual(new Map());

    document.dispatchEvent(new Event("visibilitychange"));
    await page.savedAttachmentsSettled();

    expect((await (await nextPage()).loadAttachments([id!]))!.get(id!)?.name).toBe(
      "screenshot.png",
    );
  });

  it("reports a read that fails as unreadable, so a later page can still load the file", async () => {
    const [id] = saveAttachments([screenshot()]);
    await savedAttachmentsSettled();

    const page = await nextPage();
    const get = IDBObjectStore.prototype.get;
    vi.spyOn(IDBObjectStore.prototype, "get").mockImplementationOnce(function (
      this: IDBObjectStore,
      ...args: Parameters<IDBObjectStore["get"]>
    ) {
      const request = get.apply(this, args);
      request.addEventListener("success", () => this.transaction.abort());
      return request;
    });
    expect(await page.loadAttachments([id!])).toBeNull();

    expect((await (await nextPage()).loadAttachments([id!]))!.get(id!)?.name).toBe(
      "screenshot.png",
    );
  });

  it("reads files even when marking them used fails", async () => {
    const [id] = saveAttachments([screenshot()]);
    await savedAttachmentsSettled();

    const page = await nextPage();
    abortNextPut();
    const loaded = await page.loadAttachments([id!]);
    await page.savedAttachmentsSettled();

    expect(loaded!.get(id!)?.name).toBe("screenshot.png");
  });

  it("lets another page delete the database, then saves into a new one", async () => {
    const file = screenshot();
    const [id] = saveAttachments([file]);
    await savedAttachmentsSettled();

    // Site data cleared, or an upgrade from a newer build: this page's connection must close.
    await deleteDatabase();
    expect(saveAttachments([file])).toEqual([id]);
    await savedAttachmentsSettled();

    expect((await (await nextPage()).loadAttachments([id!]))!.get(id!)?.name).toBe(
      "screenshot.png",
    );
  });

  it("names nothing, and loads nothing without failing, where IndexedDB is unavailable", async () => {
    vi.stubGlobal("indexedDB", undefined);
    const page = await nextPage();
    expect(page.saveAttachments([screenshot()])).toEqual([]);
    await page.savedAttachmentsSettled();
    expect(await page.loadAttachments(["saved-elsewhere"])).toBeNull();
    expect(await page.loadAttachments([])).toEqual(new Map());
  });
});
