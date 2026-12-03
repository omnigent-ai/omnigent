import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { savedAttachmentsSettled } from "./storedAttachments";
import {
  clearUnsentSends,
  forgetUnsentSend,
  loadSendAttachments,
  peekQueuedSends,
  peekUnsentSends,
  rememberQueuedSends,
  rememberUnsentSend,
} from "./unsentSends";

const KEY = "omnigent.unsentSends";

beforeEach(() => {
  clearUnsentSends();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("unsent-send records", () => {
  it("reads the single-record shape a previous build wrote", () => {
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ conv_1: { stableId: "s1", text: "old text", authorId: "user_a" } }),
    );

    expect(peekUnsentSends("conv_1")).toEqual([
      { stableId: "s1", text: "old text", authorId: "user_a" },
    ]);
  });

  it("keeps one record per message, and forgetting one leaves the others", () => {
    rememberUnsentSend("conv_1", { stableId: "s1", text: "one", authorId: "user_a" });
    rememberUnsentSend("conv_1", { stableId: "s2", text: "two", authorId: "user_a" });

    forgetUnsentSend("conv_1", "s1");

    expect(peekUnsentSends("conv_1").map((r) => r.text)).toEqual(["two"]);
  });

  it("replaces a message's record when it is remembered again", () => {
    rememberUnsentSend("conv_1", { stableId: "s1", text: "one", authorId: "user_a" });
    rememberUnsentSend("conv_1", { stableId: "s1", text: "one, edited", authorId: "user_a" });

    expect(peekUnsentSends("conv_1").map((r) => r.text)).toEqual(["one, edited"]);
  });

  it("records a message's attachments, and leaves them for other copies of its record", async () => {
    const send = { stableId: "s1", text: "one", authorId: "user_a" };
    const files = [new File(["png"], "screenshot.png", { type: "image/png" })];
    rememberQueuedSends("conv_1", [{ ...send, files }]);
    rememberUnsentSend("conv_1", { ...send, files });

    rememberQueuedSends("conv_1", []);
    const records = peekUnsentSends("conv_1");
    expect(records).toEqual([{ ...send, fileIds: [expect.any(String)] }]);
    const saved = await loadSendAttachments(records);
    expect(saved!.get("s1")?.map((file) => file.name)).toEqual(["screenshot.png"]);

    // A duplicated tab's copy of the record may still name them.
    forgetUnsentSend("conv_1", "s1");
    expect(peekUnsentSends("conv_1")).toEqual([]);
    expect((await loadSendAttachments(records))!.get("s1")?.map((file) => file.name)).toEqual([
      "screenshot.png",
    ]);
  });

  it("brings a queued image back on every page that inherits its record", async () => {
    const screenshot = new File(["png"], "screenshot.png", { type: "image/png" });
    rememberQueuedSends("conv_1", [
      { stableId: "s1", text: "look", authorId: "user_a", files: [screenshot] },
    ]);
    await (await import("./storedAttachments")).savedAttachmentsSettled();
    const inherited = window.sessionStorage.getItem("omnigent.queuedSends")!;

    // The tab reloads, and is duplicated before the reloaded page restores the message: both
    // pages start from the same sessionStorage. The reloaded page takes the message back.
    vi.resetModules();
    const reloaded = await import("./unsentSends");
    const first = await reloaded.loadSendAttachments(reloaded.peekQueuedSends("conv_1"));
    expect(first!.get("s1")?.map((file) => file.name)).toEqual(["screenshot.png"]);
    reloaded.rememberQueuedSends("conv_1", []);
    await (await import("./storedAttachments")).savedAttachmentsSettled();

    window.sessionStorage.setItem("omnigent.queuedSends", inherited);
    vi.resetModules();
    const duplicate = await import("./unsentSends");
    const records = duplicate.peekQueuedSends("conv_1");
    expect(records.map((send) => send.text)).toEqual(["look"]);
    const second = await duplicate.loadSendAttachments(records);
    expect(second!.get("s1")?.map((file) => file.name)).toEqual(["screenshot.png"]);
  });

  it("tells storage it can't read apart from files that are gone", async () => {
    const files = [new File(["png"], "screenshot.png", { type: "image/png" })];
    rememberQueuedSends("conv_1", [{ stableId: "s1", text: "", authorId: "user_a", files }]);
    await savedAttachmentsSettled();
    const records = peekQueuedSends("conv_1");

    vi.stubGlobal("indexedDB", undefined);
    expect(await loadSendAttachments(records)).toBeNull();
    vi.unstubAllGlobals();

    const loaded = await loadSendAttachments(records);
    expect(loaded!.get("s1")?.map((file) => file.name)).toEqual(["screenshot.png"]);
    expect(await loadSendAttachments([{ ...records[0]!, fileIds: ["expired"] }])).toEqual(
      new Map(),
    );
  });

  it("keeps a message with attachments and no text, but not one with neither", () => {
    const files = [new File(["png"], "screenshot.png", { type: "image/png" })];
    rememberQueuedSends("conv_1", [
      { stableId: "s1", text: "", authorId: "user_a", files },
      { stableId: "s2", text: "", authorId: "user_a" },
    ]);
    expect(peekQueuedSends("conv_1")).toEqual([
      { stableId: "s1", text: "", authorId: "user_a", fileIds: [expect.any(String)] },
    ]);
  });
});
