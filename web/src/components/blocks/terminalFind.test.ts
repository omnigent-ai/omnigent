import { Terminal } from "@xterm/xterm";
import { afterEach, describe, expect, it } from "vitest";
import { DEFAULT_FIND_OPTIONS } from "@/components/FindBar";
import {
  bufferTextAt,
  isSearchableQuery,
  readFindHighlight,
  TERMINAL_FIND_LIMIT,
  terminalFindColors,
  terminalFindStatus,
  terminalSearchOptions,
} from "./terminalFind";

afterEach(() => {
  document.documentElement.style.removeProperty("--warning");
});

describe("terminalFindStatus", () => {
  it("is empty without a query, and says when nothing matches", () => {
    expect(terminalFindStatus("", true, null)).toBe("");
    expect(terminalFindStatus("build", true, null)).toBe("");
    expect(terminalFindStatus("build", true, { index: -1, count: 0 })).toBe("No results");
  });

  it("counts the selected match among all of them", () => {
    expect(terminalFindStatus("build", true, { index: 0, count: 3 })).toBe("1 of 3");
    expect(terminalFindStatus("build", true, { index: 2, count: 3 })).toBe("3 of 3");
  });

  it("marks a count that reached the limit, and a selection past it", () => {
    const count = TERMINAL_FIND_LIMIT;
    expect(terminalFindStatus("e", true, { index: 4, count })).toBe(`5 of ${count}+`);
    expect(terminalFindStatus("e", true, { index: -1, count })).toBe(`${count}+ results`);
  });

  it("says an expression that doesn't compile is invalid", () => {
    expect(terminalFindStatus("(", false, null)).toBe("Invalid expression");
  });
});

describe("isSearchableQuery", () => {
  it("accepts any text, and only a regular expression that compiles", () => {
    expect(isSearchableQuery("(", DEFAULT_FIND_OPTIONS)).toBe(true);
    expect(isSearchableQuery("(", { ...DEFAULT_FIND_OPTIONS, regexp: true })).toBe(false);
    expect(isSearchableQuery("build \\d+", { ...DEFAULT_FIND_OPTIONS, regexp: true })).toBe(true);
  });
});

describe("terminalFindColors", () => {
  it("blends the highlight into the background, the selected match more strongly", () => {
    expect(terminalFindColors("#000000", "#ffffff")).toEqual({
      match: "#4d4d4d",
      activeMatch: "#b3b3b3",
    });
  });

  it("falls back to the plain highlight over a background xterm can't blend", () => {
    expect(terminalFindColors("transparent", "#d4972a")).toEqual({
      match: "#d4972a",
      activeMatch: "#d4972a",
    });
    expect(terminalFindColors("#000000", "oklch(0.7 0.1 80)").activeMatch).toMatch(
      /^#[0-9a-f]{6}$/,
    );
  });
});

describe("readFindHighlight", () => {
  it("reads the theme's highlight, falling back to the default amber", () => {
    expect(readFindHighlight()).toBe("#d4972a");
    document.documentElement.style.setProperty("--warning", "#123456");
    expect(readFindHighlight()).toBe("#123456");
  });
});

describe("terminalSearchOptions", () => {
  it("maps the find bar's toggles and paints every match", () => {
    const colors = { match: "#111111", activeMatch: "#222222" };
    expect(
      terminalSearchOptions({ caseSensitive: true, wholeWord: false, regexp: true }, colors),
    ).toEqual({
      caseSensitive: true,
      wholeWord: false,
      regex: true,
      decorations: {
        matchBackground: "#111111",
        matchOverviewRuler: "#111111",
        activeMatchBackground: "#222222",
        activeMatchColorOverviewRuler: "#222222",
      },
    });
  });
});

describe("bufferTextAt", () => {
  // A real xterm buffer, 10 columns wide, so wraps are xterm's own.
  async function buffer(output: string) {
    const term = new Terminal({ cols: 10, rows: 4, allowProposedApi: true });
    await new Promise<void>((resolve) => {
      term.write(output, resolve);
    });
    return { term, buffer: term.buffer.active };
  }

  it("reads the text at a place in one row", async () => {
    const { term, buffer: rows } = await buffer("one\r\na build");
    expect(bufferTextAt(rows, 1, 2, 5)).toBe("build");
    term.dispose();
  });

  it("follows a match onto the soft-wrapped rows after it, but not past a real line break", async () => {
    const wrapped = await buffer("xxxxxxxbuild");
    expect(bufferTextAt(wrapped.buffer, 0, 7, 5)).toBe("build");
    wrapped.term.dispose();
    const broken = await buffer("xxxxxxxbui\r\nld");
    expect(bufferTextAt(broken.buffer, 0, 7, 5)).toBe("bui");
    broken.term.dispose();
  });

  it("skips the empty cell a wide character leaves when it wraps early, as a selection does", async () => {
    // 界 is two cells wide and doesn't fit in the last column, so it starts the next row.
    const { term, buffer: rows } = await buffer("abcdefghx界");
    expect(rows.getLine(1)?.isWrapped).toBe(true);
    expect(bufferTextAt(rows, 0, 8, 2)).toBe("x界");
    term.dispose();
  });

  it("is empty past the end of the buffer", async () => {
    const { term, buffer: rows } = await buffer("one");
    expect(bufferTextAt(rows, 10, 0, 3)).toBe("");
    term.dispose();
  });
});
