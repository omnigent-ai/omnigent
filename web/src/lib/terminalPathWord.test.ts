import { describe, expect, it } from "vitest";

import {
  escapeTerminalPath,
  hasRefusedPathCharacter,
  terminalPathsInput,
} from "./terminalPathWord";

// The refused code points, written out from Unicode's data so the encoder's property classes are
// checked against an independent table: [first, last] inclusive.
const C0_DEL_C1: [number, number][] = [
  [0x0000, 0x001f],
  [0x007f, 0x009f],
];
const SURROGATES: [number, number][] = [[0xd800, 0xdfff]];
const LINE_AND_PARAGRAPH_SEPARATORS: [number, number][] = [[0x2028, 0x2029]];
const BIDI_CONTROLS: [number, number][] = [
  [0x061c, 0x061c],
  [0x200e, 0x200f],
  [0x202a, 0x202e],
  [0x2066, 0x2069],
];
const INTERLINEAR_ANNOTATION: [number, number][] = [[0xfff9, 0xfffb]];
// DerivedCoreProperties.txt, Default_Ignorable_Code_Point.
const DEFAULT_IGNORABLES: [number, number][] = [
  [0x00ad, 0x00ad],
  [0x034f, 0x034f],
  [0x061c, 0x061c],
  [0x115f, 0x1160],
  [0x17b4, 0x17b5],
  [0x180b, 0x180f],
  [0x200b, 0x200f],
  [0x202a, 0x202e],
  [0x2060, 0x206f],
  [0x3164, 0x3164],
  [0xfe00, 0xfe0f],
  [0xfeff, 0xfeff],
  [0xffa0, 0xffa0],
  [0xfff0, 0xfff8],
  [0x1bca0, 0x1bca3],
  [0x1d173, 0x1d17a],
  [0xe0000, 0xe0fff],
];
const REFUSED_RANGES = [
  ...C0_DEL_C1,
  ...SURROGATES,
  ...LINE_AND_PARAGRAPH_SEPARATORS,
  ...BIDI_CONTROLS,
  ...INTERLINEAR_ANNOTATION,
  ...DEFAULT_IGNORABLES,
];

function refusedByTable(code: number): boolean {
  return REFUSED_RANGES.some(([first, last]) => code >= first && code <= last);
}

function hex(code: number): string {
  return `U+${code.toString(16).toUpperCase().padStart(4, "0")}`;
}

const LITERAL_ASCII = new Set(
  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.,/:@%+",
);

describe("escapeTerminalPath", () => {
  it("leaves a plain path as it is", () => {
    expect(escapeTerminalPath("/Users/example/notes-2024_v1.2.txt")).toBe(
      "/Users/example/notes-2024_v1.2.txt",
    );
  });

  // Every printable ASCII character outside the literal set is backslash-escaped.
  it.each(Array.from({ length: 0x7f - 0x20 }, (_, index) => String.fromCodePoint(0x20 + index)))(
    "types %j in a path as one shell word",
    (character) => {
      const expected = LITERAL_ASCII.has(character) ? character : `\\${character}`;
      expect(escapeTerminalPath(`/a${character}b`)).toBe(`/a${expected}b`);
    },
  );

  // zsh expands `=cmd` at a word's start and `~` (extended_glob) anywhere.
  it.each([
    ["~", "\\~"],
    ["~/notes", "\\~/notes"],
    ["/a~b", "/a\\~b"],
    ["/notes~", "/notes\\~"],
    ["=", "\\="],
    ["=ls", "\\=ls"],
    ["/a=b", "/a\\=b"],
    ["/notes=", "/notes\\="],
    ["/~=~", "/\\~\\=\\~"],
  ])("escapes %j as %j", (path, expected) => {
    expect(escapeTerminalPath(path)).toBe(expected);
  });

  it.each([
    [
      "spaces",
      "/Users/example/My Folder/shot one.png",
      "/Users/example/My\\ Folder/shot\\ one.png",
    ],
    ["quotes", `/tmp/it's "x"`, `/tmp/it\\'s\\ \\"x\\"`],
    ["shell syntax", "/tmp/a;rm -rf $HOME`id`|x&y", "/tmp/a\\;rm\\ -rf\\ \\$HOME\\`id\\`\\|x\\&y"],
    ["globs and braces", "/tmp/*?[a]{b,c}", "/tmp/\\*\\?\\[a\\]\\{b,c\\}"],
    ["history and comments", "/tmp/!x#y^z", "/tmp/\\!x\\#y\\^z"],
    ["parentheses and redirects", "/tmp/(a)<b>", "/tmp/\\(a\\)\\<b\\>"],
    ["a backslash", "/tmp/a\\b", "/tmp/a\\\\b"],
  ])("escapes %s", (_case, path, expected) => {
    expect(escapeTerminalPath(path)).toBe(expected);
  });

  // macOS stores names decomposed (NFD); the word must still name the same file.
  it.each([
    ["precomposed", "/tmp/caf\u00e9", "/tmp/caf\u00e9"],
    ["decomposed", "/tmp/cafe\u0301", "/tmp/cafe\u0301"],
    ["CJK", "/tmp/日本語", "/tmp/日本語"],
    ["emoji", "/tmp/📁 files", "/tmp/📁\\ files"],
    ["a non-breaking space", "/tmp/a\u00a0b", "/tmp/a\u00a0b"],
  ])("keeps %s characters unchanged", (_case, path, expected) => {
    expect(escapeTerminalPath(path)).toBe(expected);
  });

  it("refuses an empty path", () => {
    expect(escapeTerminalPath("")).toBeNull();
  });

  it.each(
    [
      ...Array.from({ length: 0x20 }, (_, index) => index),
      0x7f,
      ...Array.from({ length: 0x20 }, (_, index) => 0x80 + index),
    ].map((code) => [hex(code), code]),
  )("refuses the control character %s", (_label, code) => {
    expect(escapeTerminalPath(`/tmp/a${String.fromCodePoint(code)}b`)).toBeNull();
  });

  it.each(
    [
      0x2028, 0x2029, 0x061c, 0x200e, 0x200f, 0x202a, 0x202b, 0x202c, 0x202d, 0x202e, 0x2066,
      0x2067, 0x2068, 0x2069, 0xfff9, 0xfffa, 0xfffb,
    ].map((code) => [hex(code), code]),
  )("refuses the separator, bidi or annotation character %s", (_label, code) => {
    expect(escapeTerminalPath(`/tmp/a${String.fromCodePoint(code)}b`)).toBeNull();
  });

  // Both ends of every default-ignorable range, plus a code point in its middle.
  it.each(
    DEFAULT_IGNORABLES.flatMap(([first, last]) => [
      first,
      Math.floor((first + last) / 2),
      last,
    ]).map((code) => [hex(code), code]),
  )("refuses the invisible character %s", (_label, code) => {
    expect(escapeTerminalPath(`/tmp/a${String.fromCodePoint(code)}b`)).toBeNull();
  });

  // ESC would let a name end bracketed paste early with ESC [201~.
  it("refuses a name that tries to end bracketed paste", () => {
    expect(escapeTerminalPath("/tmp/\u001b[201~rm -rf ~")).toBeNull();
  });
});

describe("hasRefusedPathCharacter", () => {
  // Every code point, against the table above: the property classes match it exactly.
  it("refuses exactly the tabled code points across all of Unicode", () => {
    const mismatches: string[] = [];
    for (let code = 0; code <= 0x10ffff; code += 1) {
      const character = String.fromCodePoint(code);
      if (hasRefusedPathCharacter(character) !== refusedByTable(code)) mismatches.push(hex(code));
    }
    expect(mismatches).toEqual([]);
  });
});

describe("terminalPathsInput", () => {
  it("types each path as a word, in order, with a trailing space and no Enter", () => {
    expect(terminalPathsInput(["/Users/example/Some Folder", "/tmp/a.png"])).toBe(
      "/Users/example/Some\\ Folder /tmp/a.png ",
    );
  });

  it("types nothing when any path can't be typed", () => {
    expect(terminalPathsInput(["/tmp/a.png", "/tmp/b\u202e.png"])).toBeNull();
    expect(terminalPathsInput(["/tmp/a.png", ""])).toBeNull();
    expect(terminalPathsInput([])).toBeNull();
  });
});
