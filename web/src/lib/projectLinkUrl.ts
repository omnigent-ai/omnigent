import { parseHttpUrl } from "./openLinkInApp";

/** Stored destinations must be absolute and safe to open without reinterpretation. */
export function safeProjectLinkUrl(destination: string | null | undefined): string | null {
  if (
    !destination ||
    !/^https?:\/\//i.test(destination) ||
    /[\s\\]/.test(destination) ||
    Array.from(destination).some(
      (character) => character.charCodeAt(0) < 32 || character.charCodeAt(0) === 127,
    )
  )
    return null;
  const parsed = parseHttpUrl(destination);
  return parsed && !parsed.username && !parsed.password ? destination : null;
}
