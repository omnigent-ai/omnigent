// Guards side-chat name storage, account isolation, and malformed persisted data.
import { afterEach, describe, expect, it } from "vitest";
import { readSideChatNames, saveSideChatNames, sideChatNamesKey } from "./sideChatNames";

afterEach(() => {
  localStorage.clear();
});

describe("side-chat names", () => {
  it("keeps each account's names apart and drops a session left without names", () => {
    expect(saveSideChatNames("user_a", "conv_1", { side_1: "Auth bug" })).toBe(true);
    saveSideChatNames("user_b", "conv_1", { side_1: "Theirs" });

    expect(readSideChatNames("user_a", "conv_1")).toEqual({ side_1: "Auth bug" });
    expect(readSideChatNames("user_b", "conv_1")).toEqual({ side_1: "Theirs" });
    expect(readSideChatNames(null, "conv_1")).toEqual({});

    saveSideChatNames("user_a", "conv_1", {});
    expect(localStorage.getItem(sideChatNamesKey("user_a"))).toBeNull();
    expect(readSideChatNames("user_b", "conv_1")).toEqual({ side_1: "Theirs" });
  });

  it("reads only well-formed entries, keeping a `__proto__` tab id", () => {
    localStorage.setItem(
      sideChatNamesKey("user_a"),
      '[{"id":"conv_1","names":{"__proto__":"Proto","":"No id","blank":"  ","number":3}},' +
        '{"names":{"side_1":"No session"}},"junk"]',
    );
    const names = readSideChatNames("user_a", "conv_1");
    expect(Object.keys(names)).toEqual(["__proto__"]);
    expect(names["__proto__"]).toBe("Proto");

    localStorage.setItem(sideChatNamesKey("user_a"), "not json");
    expect(readSideChatNames("user_a", "conv_1")).toEqual({});
  });
});
