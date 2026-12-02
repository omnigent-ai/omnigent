import "fake-indexeddb/auto";
import { beforeEach, describe, expect, it } from "vitest";

import {
  clearUnsentSends,
  forgetUnsentSend,
  loadSendAttachments,
  peekUnsentSends,
  rememberQueuedSends,
  rememberUnsentSend,
} from "./unsentSends";

const KEY = "omnigent.unsentSends";

beforeEach(() => {
  clearUnsentSends();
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

  it("keeps a message's attachments until no record holds it", async () => {
    const send = { stableId: "s1", text: "one", authorId: "user_a" };
    const files = [new File(["png"], "screenshot.png", { type: "image/png" })];
    rememberQueuedSends("conv_1", [{ ...send, files }]);
    rememberUnsentSend("conv_1", { ...send, files });

    rememberQueuedSends("conv_1", []);
    const records = peekUnsentSends("conv_1");
    expect(records).toEqual([{ ...send, filesKey: expect.stringMatching(/\/send:s1$/) }]);
    const saved = await loadSendAttachments(records);
    expect(saved.get("s1")?.map((file) => file.name)).toEqual(["screenshot.png"]);

    forgetUnsentSend("conv_1", "s1");
    expect(await loadSendAttachments(records)).toEqual(new Map());
  });
});
