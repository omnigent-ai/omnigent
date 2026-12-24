// Guards trusted mention boundaries, adjacent matches, and UTF-16 offsets.
import { describe, expect, it } from "vitest";
import { ticketMentionMatcher } from "./ChatMarkdown";

const a = { form: "a", label: "A" };
const b = { form: "b", label: "B" };
const matches = ticketMentionMatcher([a, b]);

describe("ticketMentionMatcher", () => {
  it.each(["x", "7", "_", "@", "é", "１", "\u{10400}", "\u0345"])(
    "rejects a mention after %s",
    (prefix) => {
      expect(matches(`${prefix}@a`)).toEqual([]);
    },
  );

  it.each(["", " ", ",", ".", "!", "\n", "😀", "x\n", "x\r", "x\r\n", "x\u2028", "x\u2029"])(
    "matches a mention after %j with its original offsets",
    (prefix) => {
      expect(matches(`${prefix}@a`)).toEqual([
        { start: prefix.length, end: prefix.length + 2, mention: a },
      ]);
    },
  );

  it.each([" ", ","])("keeps both mentions separated by %j", (separator) => {
    expect(matches(`@a${separator}@b`)).toEqual([
      { start: 0, end: 2, mention: a },
      { start: 3, end: 5, mention: b },
    ]);
  });

  it("keeps a boundary supplied by the previous mention's final punctuation", () => {
    const punctuated = { form: "a!", label: "A!" };
    const next = { form: "!b", label: "!B" };
    expect(ticketMentionMatcher([punctuated, next])("@a!@!b")).toEqual([
      { start: 0, end: 3, mention: punctuated },
      { start: 3, end: 6, mention: next },
    ]);
  });

  it("finds a valid mention inside a longer form with a rejected boundary", () => {
    const longer = { form: "a @b", label: "A and B" };
    expect(ticketMentionMatcher([longer, b])("x@a @b")).toEqual([{ start: 4, end: 6, mention: b }]);
  });
});
