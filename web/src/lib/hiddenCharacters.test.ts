import { describe, expect, it } from "vitest";
import { countHiddenCharacters, revealHiddenCharacters } from "./hiddenCharacters";

describe("hidden characters", () => {
  it("leaves ordinary text, tabs and newlines alone", () => {
    const text = "Keep payments safe.\n- Ship weekly.\t(é, 中, 😀)";
    expect(countHiddenCharacters(text)).toBe(0);
    expect(revealHiddenCharacters(text)).toBe(text);
  });

  it.each([
    ["a Unicode tag", "\u{E0041}", "⟨U+E0041⟩"],
    ["an unassigned tag code point", "\u{E0000}", "⟨U+E0000⟩"],
    ["a zero-width space", "​", "⟨U+200B⟩"],
    ["a bidi override", "‮", "⟨U+202E⟩"],
    ["a byte order mark", "﻿", "⟨U+FEFF⟩"],
    ["a bell control", "\u0007", "⟨U+0007⟩"],
    ["a carriage return", "\r", "⟨U+000D⟩"],
    ["a variation selector", "️", "⟨U+FE0F⟩"],
    ["a supplementary variation selector", "\u{E0100}", "⟨U+E0100⟩"],
  ])("shows %s as its code point", (_name, character, shown) => {
    expect(countHiddenCharacters(`a${character}b`)).toBe(1);
    expect(revealHiddenCharacters(`a${character}b`)).toBe(`a${shown}b`);
  });

  it("counts every hidden character in a tag-spelled instruction", () => {
    const hidden = [..."ignore"].map((letter) =>
      String.fromCodePoint(0xe0000 + letter.charCodeAt(0)),
    );
    const text = `Ship weekly.${hidden.join("")}`;
    expect(countHiddenCharacters(text)).toBe(6);
    expect(revealHiddenCharacters(text)).toBe(
      "Ship weekly.⟨U+E0069⟩⟨U+E0067⟩⟨U+E006E⟩⟨U+E006F⟩⟨U+E0072⟩⟨U+E0065⟩",
    );
  });
});
