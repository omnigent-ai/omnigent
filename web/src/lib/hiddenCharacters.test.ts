import { describe, expect, it } from "vitest";
import { countHiddenCharacters, revealHiddenCharacters } from "./hiddenCharacters";

// Built from code points so no invisible character sits raw in this file.
const char = (...codePoints: number[]) => String.fromCodePoint(...codePoints);

describe("hidden characters", () => {
  it("leaves ordinary text, tabs, newlines and emoji alone", () => {
    const heart = char(0x2764, 0xfe0f);
    const family = char(0x1f468, 0x200d, 0x1f469, 0x200d, 0x1f467);
    const keycap = `#${char(0xfe0f, 0x20e3)}`;
    const text = `Keep payments safe.\n- Ship weekly.\t(${char(0xe9)}, ${char(0x4e2d)}, ${heart} ${family} ${keycap})`;
    expect(countHiddenCharacters(text)).toBe(0);
    expect(revealHiddenCharacters(text)).toBe(text);
  });

  it.each([
    ["a Unicode tag", 0xe0041],
    ["an unassigned tag code point", 0xe0000],
    ["a zero-width space", 0x200b],
    ["a zero-width joiner between letters", 0x200d],
    ["a bidi override", 0x202e],
    ["a byte order mark", 0xfeff],
    ["a bell control", 0x07],
    ["a carriage return", 0x0d],
    ["a variation selector after a letter", 0xfe0f],
    ["a supplementary variation selector", 0xe0100],
    ["a Mongolian variation selector", 0x180b],
    ["a Hangul filler", 0x3164],
    ["a halfwidth Hangul filler", 0xffa0],
    ["a braille blank", 0x2800],
    ["a combining grapheme joiner", 0x034f],
    ["a Khmer inherent vowel", 0x17b4],
    ["a second Khmer inherent vowel", 0x17b5],
    ["a soft hyphen", 0x00ad],
  ])("shows %s as its code point", (_name, codePoint) => {
    const shown = `⟨U+${codePoint.toString(16).toUpperCase().padStart(4, "0")}⟩`;
    expect(countHiddenCharacters(`a${char(codePoint)}b`)).toBe(1);
    expect(revealHiddenCharacters(`a${char(codePoint)}b`)).toBe(`a${shown}b`);
  });

  it("counts every hidden character in a tag-spelled instruction", () => {
    const hidden = [..."ignore"].map((letter) => char(0xe0000 + letter.charCodeAt(0)));
    const text = `Ship weekly.${hidden.join("")}`;
    expect(countHiddenCharacters(text)).toBe(6);
    expect(revealHiddenCharacters(text)).toBe(
      "Ship weekly.⟨U+E0069⟩⟨U+E0067⟩⟨U+E006E⟩⟨U+E006F⟩⟨U+E0072⟩⟨U+E0065⟩",
    );
  });

  it("exempts only the one selector or joiner an emoji needs", () => {
    // Tags after a black flag still count, as they can spell text there too.
    const tagged = `${char(0x1f3f4)}${[..."hi"].map((letter) => char(0xe0000 + letter.charCodeAt(0))).join("")}${char(0xe007f)}`;
    expect(countHiddenCharacters(tagged)).toBe(3);
    expect(revealHiddenCharacters(tagged)).toBe(`${char(0x1f3f4)}⟨U+E0068⟩⟨U+E0069⟩⟨U+E007F⟩`);
    // A second presentation selector isn't next to the emoji, so it's hidden.
    const doubled = char(0x2764, 0xfe0f, 0xfe0f);
    expect(countHiddenCharacters(doubled)).toBe(1);
    expect(revealHiddenCharacters(doubled)).toBe(`${char(0x2764, 0xfe0f)}⟨U+FE0F⟩`);
  });
});
