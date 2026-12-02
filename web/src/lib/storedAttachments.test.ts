import "fake-indexeddb/auto";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  attachmentsKey,
  forgetAttachments,
  loadAttachments,
  resetStoredAttachments,
  SAVED_ATTACHMENTS_TTL_MS,
  saveAttachments,
  savedAttachmentsSettled,
} from "./storedAttachments";
import { installWebLocks } from "@/test/webLocks";

const screenshot = () => new File(["png bytes"], "screenshot.png", { type: "image/png" });

async function contents(files: File[] | undefined) {
  return Promise.all((files ?? []).map(async (file) => [file.name, file.type, await file.text()]));
}

/** Another page of this origin, with its own module state. */
async function anotherPage() {
  vi.resetModules();
  return import("./storedAttachments");
}

describe("stored attachments", () => {
  afterEach(async () => {
    vi.restoreAllMocks();
    Reflect.deleteProperty(navigator, "locks");
    await resetStoredAttachments();
  });

  it("brings saved files back to the next page, which takes them under its own key", async () => {
    const key = attachmentsKey("send:one");
    saveAttachments(key, [screenshot()]);
    await savedAttachmentsSettled();

    const nextPage = await anotherPage();
    const loaded = await nextPage.loadAttachments([key, attachmentsKey("send:other")]);
    expect([...loaded.keys()]).toEqual([key]);
    expect(await contents(loaded.get(key))).toEqual([["screenshot.png", "image/png", "png bytes"]]);

    const taken = (await nextPage.takeAttachments([key]))!.get(key)!;
    expect(taken.key).not.toBe(key);
    expect(taken.key.startsWith(nextPage.attachmentsKey(""))).toBe(true);
    expect(await contents((await nextPage.loadAttachments([taken.key])).get(taken.key))).toEqual([
      ["screenshot.png", "image/png", "png bytes"],
    ]);
  });

  it("leaves an open page's attachments to it, and lets every page that inherits them take them", async () => {
    const held = installWebLocks();
    const owner = await anotherPage();
    const key = owner.attachmentsKey("draft:shared");
    owner.saveAttachments(key, [screenshot()]);
    await owner.savedAttachmentsSettled();

    // A duplicate of this tab, which started with the same key.
    const duplicate = await anotherPage();
    expect((await duplicate.takeAttachments([key]))?.size).toBe(1);
    duplicate.forgetAttachments(key);
    await duplicate.savedAttachmentsSettled();
    expect((await owner.loadAttachments([key])).size).toBe(1);

    // This page reloads, and is duplicated before the next one has saved its own keys.
    held.delete([...held].find((name) => name.endsWith(key.split("/")[0]!))!);
    const [reloaded, duplicated] = [await anotherPage(), await anotherPage()];
    expect((await reloaded.takeAttachments([key]))?.size).toBe(1);
    expect((await duplicated.takeAttachments([key]))?.size).toBe(1);
    // Its page gone, a page that no longer needs the key may delete it.
    reloaded.forgetAttachments(key);
    await reloaded.savedAttachmentsSettled();
    expect(await reloaded.loadAttachments([key])).toEqual(new Map());
  });

  it("doesn't let a delete overtake the save before it", async () => {
    const [first, second] = [attachmentsKey("draft:a"), attachmentsKey("draft:b")];
    saveAttachments(first, [screenshot()]);
    forgetAttachments(first);
    const replacement = new File(["text"], "notes.txt", { type: "text/plain" });
    saveAttachments(second, [screenshot()]);
    forgetAttachments(second);
    saveAttachments(second, [replacement]);

    const loaded = await loadAttachments([first, second]);
    expect([...loaded.keys()]).toEqual([second]);
    expect(await contents(loaded.get(second))).toEqual([["notes.txt", "text/plain", "text"]]);
  });

  it("saves files again after a delete asked for while they loaded", async () => {
    const key = attachmentsKey("draft:a");
    saveAttachments(key, [screenshot()]);
    const loading = loadAttachments([key]);
    forgetAttachments(key);
    saveAttachments(key, (await loading).get(key)!);

    expect((await loadAttachments([key])).size).toBe(1);
  });

  it("keeps files a page asks for, however long ago they were saved", async () => {
    const savedAt = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(savedAt);
    const key = attachmentsKey("draft:open-for-days");
    saveAttachments(key, [screenshot()]);
    await savedAttachmentsSettled();

    // The tab stayed open past the expiry without changing its draft, then reloads.
    vi.spyOn(Date, "now").mockReturnValue(savedAt + SAVED_ATTACHMENTS_TTL_MS + 1);
    const reloaded = await anotherPage();
    expect((await reloaded.takeAttachments([key]))?.size).toBe(1);
  });

  it("deletes files saved more than a day ago that no page asks for, but an open page's", async () => {
    const held = installWebLocks();
    const owner = await anotherPage();
    const savedAt = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(savedAt);
    const key = owner.attachmentsKey("send:old");
    owner.saveAttachments(key, [screenshot()]);
    await owner.savedAttachmentsSettled();

    vi.spyOn(Date, "now").mockReturnValue(savedAt + SAVED_ATTACHMENTS_TTL_MS + 1);
    const otherPage = await anotherPage();
    const fresh = otherPage.attachmentsKey("send:fresh");
    expect(await otherPage.loadAttachments([fresh])).toEqual(new Map());
    expect((await owner.loadAttachments([key])).size).toBe(1);

    held.clear();
    await otherPage.loadAttachments([fresh]);
    expect(await owner.loadAttachments([key])).toEqual(new Map());
  });

  it("loads nothing, without failing, where IndexedDB is unavailable", async () => {
    vi.stubGlobal("indexedDB", undefined);
    try {
      const page = await anotherPage();
      const key = page.attachmentsKey("send:one");
      page.saveAttachments(key, [screenshot()]);
      await page.savedAttachmentsSettled();
      expect(await page.loadAttachments([key])).toEqual(new Map());
      expect(await page.takeAttachments([key])).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
