// Limits and display helpers shared by every place that writes or shows a project mandate.

/** Most UTF-8 bytes a mandate may hold; mirrors `PROJECT_MANDATE_MAX_BYTES` on the server. */
export const MANDATE_MAX_BYTES = 32_000;
/** Most characters a mandate may take once stored as JSON; mirrors `PROJECT_MANDATE_MAX_STORED`. */
export const MANDATE_MAX_STORED = 40_000;

const encoder = new TextEncoder();
const SHORT_ESCAPES = new Set(['"', "\\", "\n", "\r", "\t", "\b", "\f"]);

/** The mandate's size in UTF-8 bytes. */
export function mandateBytes(text: string): number {
  return encoder.encode(text).length;
}

/** The mandate's length as the server stores it: JSON with everything but printable ASCII escaped. */
function storedLength(text: string): number {
  let length = 2;
  for (const character of text) {
    const code = character.codePointAt(0) ?? 0;
    if (SHORT_ESCAPES.has(character)) length += 2;
    else if (code >= 0x20 && code <= 0x7e) length += 1;
    else length += code > 0xffff ? 12 : 6;
  }
  return length;
}

/** Whether the server would refuse *text* as a mandate. Non-ASCII text can fit the byte
 * limit yet escape past the stored one. */
export function mandateTooLarge(text: string): boolean {
  return mandateBytes(text) > MANDATE_MAX_BYTES || storedLength(text) > MANDATE_MAX_STORED;
}

// Document-scale headings for a long mandate: distinct from body text, but sized for a panel.
export const MANDATE_PREVIEW_CLASS =
  "text-sm [&_[data-streamdown=heading-1]]:text-lg [&_[data-streamdown=heading-2]]:text-base [&_[data-streamdown=heading-3]]:text-sm [&_[data-streamdown^=heading]]:mt-5 [&_[data-streamdown^=heading]]:mb-1.5";

/** Whether two mandates read the same, ignoring trailing blank lines. */
export function sameMandate(left: string, right: string): boolean {
  return left.replace(/\n+$/, "") === right.replace(/\n+$/, "");
}
