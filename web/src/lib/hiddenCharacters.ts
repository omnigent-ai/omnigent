// Characters a person can't see but a model reads: format characters (zero-width,
// bidi controls, Unicode tags), controls other than tab and newline, unassigned code
// points, variation selectors, which can carry text inside other characters, and
// letters and symbols that render blank (Hangul fillers, the braille blank).
const HIDDEN_CHARACTER =
  /^(?:[\p{Cf}\p{Cn}\p{Variation_Selector}\u{115F}\u{1160}\u{3164}\u{FFA0}\u{2800}]|(?![\t\n])\p{Cc})$/u;
const EMOJI = /^[\p{Extended_Pictographic}\p{Emoji_Modifier}]$/u;
const KEYCAP_BASE = /^[#*0-9]$/;
const TEXT_PRESENTATION = String.fromCodePoint(0xfe0e);
const EMOJI_PRESENTATION = String.fromCodePoint(0xfe0f);
const ZERO_WIDTH_JOINER = String.fromCodePoint(0x200d);

/**
 * Whether *characters[index]* is part of an ordinary emoji, so it isn't hiding anything: a
 * text or emoji presentation selector right after an emoji or keycap base, or a joiner
 * between two emoji (as in a family or a flag).
 */
function partOfEmoji(characters: readonly string[], index: number): boolean {
  const character = characters[index];
  const before = characters[index - 1] ?? "";
  if (character === TEXT_PRESENTATION || character === EMOJI_PRESENTATION)
    return EMOJI.test(before) || KEYCAP_BASE.test(before);
  if (character === ZERO_WIDTH_JOINER) {
    const after = characters[index + 1] ?? "";
    return (EMOJI.test(before) || before === EMOJI_PRESENTATION) && EMOJI.test(after);
  }
  return false;
}

/** Each character of *text*, and whether it would render as nothing. */
function scan(text: string): { character: string; hidden: boolean }[] {
  const characters = Array.from(text);
  return characters.map((character, index) => ({
    character,
    hidden: HIDDEN_CHARACTER.test(character) && !partOfEmoji(characters, index),
  }));
}

/** How many characters in *text* would render as nothing. */
export function countHiddenCharacters(text: string): number {
  return scan(text).filter(({ hidden }) => hidden).length;
}

/** *text* with each hidden character shown as its code point, e.g. ⟨U+E0041⟩. */
export function revealHiddenCharacters(text: string): string {
  return scan(text)
    .map(({ character, hidden }) =>
      hidden
        ? `⟨U+${(character.codePointAt(0) ?? 0).toString(16).toUpperCase().padStart(4, "0")}⟩`
        : character,
    )
    .join("");
}
