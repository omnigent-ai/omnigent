const STORAGE_KEY = "omnigent:session-clipboard-key";
export const SESSION_CLIPBOARD_KEY_ATTRIBUTE = "data-omnigent-session-key";
let memoryKey: string | undefined;

/** A browser profile's key for recognizing its own session clipboard chips. */
export function sessionClipboardKey(): string {
  if (memoryKey) return memoryKey;
  try {
    const existing = localStorage.getItem(STORAGE_KEY);
    if (existing) return existing;
    const key = crypto.randomUUID();
    localStorage.setItem(STORAGE_KEY, key);
    return key;
  } catch {
    try {
      memoryKey = crypto.randomUUID();
      return memoryKey;
    } catch {
      return "";
    }
  }
}
