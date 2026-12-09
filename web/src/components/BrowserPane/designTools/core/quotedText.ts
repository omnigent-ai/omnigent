// Page text as the design tools' messages quote it.

// Characters JSON leaves literal that would still break a message line or hide text.
const LITERAL_BREAKS = /[\u007F-\u009F\u2028\u2029​‎‏‪-‮⁠⁦-⁩﻿]/g;

/** Page text in a message, exactly: one escaped, quoted line. */
export function quoted(value: unknown): string {
  const text = typeof value === "string" ? value : "";
  return JSON.stringify(text).replace(
    LITERAL_BREAKS,
    (char) => `\\u${char.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
}
