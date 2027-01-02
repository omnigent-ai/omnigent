// The file-diff endpoint's `content_state`: the runner sends no text for a
// binary file or one past the Files panel's read cap, only this marker.

export type NoTextDiffState = "binary" | "too_large";

/** What a diff shows in place of text for a file the runner won't diff as text. */
export const NO_TEXT_DIFF: Record<NoTextDiffState, string> = {
  binary: "Binary file",
  too_large: "Too large to diff",
};
