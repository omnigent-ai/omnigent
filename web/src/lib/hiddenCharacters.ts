// Characters a person can't see but a model reads: format characters (zero-width,
// bidi controls, Unicode tags), controls other than tab and newline, unassigned code
// points, and variation selectors, which can carry text inside other characters.
const HIDDEN_CHARACTER = /[\p{Cf}\p{Cn}\u{FE00}-\u{FE0F}\u{E0100}-\u{E01EF}]|(?![\t\n])\p{Cc}/gu;

/** How many characters in *text* would render as nothing. */
export function countHiddenCharacters(text: string): number {
  return text.match(HIDDEN_CHARACTER)?.length ?? 0;
}

/** *text* with each hidden character shown as its code point, e.g. ⟨U+E0041⟩. */
export function revealHiddenCharacters(text: string): string {
  return text.replace(
    HIDDEN_CHARACTER,
    (character) =>
      `⟨U+${(character.codePointAt(0) ?? 0).toString(16).toUpperCase().padStart(4, "0")}⟩`,
  );
}
