import { createContext, useContext } from "react";

/**
 * The conversation whose transcript a subtree is rendered in: its id, `null` for a transcript
 * that has no conversation, or `undefined` outside any transcript.
 *
 * The main transcript follows the chat store, which switches before the route does, so for a
 * moment it shows one conversation while route-bound context still names the previous one.
 */
export const DisplayedTranscriptContext = createContext<string | null | undefined>(undefined);

export function useDisplayedTranscriptId(): string | null | undefined {
  return useContext(DisplayedTranscriptContext);
}
