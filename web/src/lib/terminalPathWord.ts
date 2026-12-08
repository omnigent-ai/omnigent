// How a path goes into a terminal: as one POSIX shell word, the way a native terminal types a
// dropped file, and the form Claude Code and Codex read as a pasted file.

// ASCII characters shells and agents read literally; every other ASCII character gets a backslash.
// `~` and `=` are escaped too: zsh expands `=cmd` at a word's start and `~` under extended_glob.
const LITERAL = /^[A-Za-z0-9_\-.,/:@%+]$/;

// Characters no paste can carry safely: controls (C0, DEL, C1), line and paragraph separators,
// bidi controls, interlinear annotation, invisible default-ignorables (which make the echoed
// command read differently from what runs) and lone surrogates, which no real path holds.
const REFUSED =
  /[\p{Cc}\p{Cs}\p{Zl}\p{Zp}\p{Bidi_Control}\u{FFF9}-\u{FFFB}\p{Default_Ignorable_Code_Point}]/u;

/** Whether `path` holds a character a typed path must never carry. */
export function hasRefusedPathCharacter(path: string): boolean {
  return REFUSED.test(path);
}

/**
 * `path` as one backslash-escaped shell word, or null when it holds a refused character or is
 * empty. Non-ASCII characters stay as they are, unnormalized, so the word still names the file.
 */
export function escapeTerminalPath(path: string): string | null {
  if (path === "" || hasRefusedPathCharacter(path)) return null;
  let word = "";
  for (const character of path) {
    const code = character.codePointAt(0) ?? 0;
    word += code > 0x7f || LITERAL.test(character) ? character : `\\${character}`;
  }
  return word;
}

/** The words for `paths`, space-separated with a trailing space, or null if any can't be typed. */
export function terminalPathsInput(paths: readonly string[]): string | null {
  if (paths.length === 0) return null;
  const words = paths.map(escapeTerminalPath);
  if (words.some((word) => word === null)) return null;
  return `${words.join(" ")} `;
}
