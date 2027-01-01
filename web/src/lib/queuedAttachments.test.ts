import "fake-indexeddb/auto";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  forgetQueuedAttachments,
  loadQueuedAttachments,
  QUEUED_ATTACHMENTS_LOAD_TIMEOUT_MS,
  QUEUED_ATTACHMENTS_TTL_MS,
  resetQueuedAttachmentsForTests,
  saveQueuedAttachments,
} from "./queuedAttachments";

afterEach(async () => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  await resetQueuedAttachmentsForTests();
});

function screenshot(): File {
  return new File([new Uint8Array([137, 80, 78, 71])], "shot.png", {
    type: "image/png",
    lastModified: 1_700_000_000_000,
  });
}

describe("queued attachments", () => {
  it("hands a queued message's files back under its id", async () => {
    await saveQueuedAttachments("s1", [screenshot()]);

    const files = await loadQueuedAttachments(["s1", "s2"]);

    expect([...files.keys()]).toEqual(["s1"]);
    const [file] = files.get("s1") ?? [];
    expect(file).toMatchObject({
      name: "shot.png",
      type: "image/png",
      lastModified: 1_700_000_000_000,
    });
    expect([...new Uint8Array(await file!.arrayBuffer())]).toEqual([137, 80, 78, 71]);
  });

  it("drops a message's files once it is forgotten, even when the save is still writing", async () => {
    void saveQueuedAttachments("s1", [screenshot()]);
    void forgetQueuedAttachments("s1");

    expect((await loadQueuedAttachments(["s1"])).size).toBe(0);
  });

  it("drops files kept longer than a day", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    await saveQueuedAttachments("s1", [screenshot()]);

    vi.setSystemTime(Date.now() + QUEUED_ATTACHMENTS_TTL_MS + 1);

    expect((await loadQueuedAttachments(["s1"])).size).toBe(0);
  });

  it("yields no files when IndexedDB is unavailable", async () => {
    vi.stubGlobal("indexedDB", undefined);

    await expect(saveQueuedAttachments("s1", [screenshot()])).resolves.toBeUndefined();
    expect((await loadQueuedAttachments(["s1"])).size).toBe(0);
  });

  it("goes on without the files when the store doesn't answer", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("indexedDB", { open: () => ({}) });

    const loading = loadQueuedAttachments(["s1"]);
    await vi.advanceTimersByTimeAsync(QUEUED_ATTACHMENTS_LOAD_TIMEOUT_MS);

    expect((await loading).size).toBe(0);
  });
});
