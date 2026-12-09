// Whether diffs soft-wrap long lines: the file viewer's saved preference, so every review in
// every tab and window wraps alike, follows a change made in any of them, and survives a reload.

import { useCallback } from "react";
import { useFileViewPreference, writeFileViewPreference } from "@/lib/fileViewPreferences";

export function useSavedWrapLines(): [boolean, (wrap: boolean) => void] {
  const wrapLines = useFileViewPreference("wrapLines");
  const changeWrapLines = useCallback(
    (wrap: boolean) => writeFileViewPreference("wrapLines", wrap),
    [],
  );
  return [wrapLines, changeWrapLines];
}
