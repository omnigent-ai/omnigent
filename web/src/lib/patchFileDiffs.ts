// A PR's or commit's unified patch as the review's per-file diffs. The highlighting workers outlive
// a review and serve every review in the window, keyed by each diff's cacheKey; without one, the
// diff library keys a diff by its path alone, so another PR's diff of the same file would lend it
// highlighted lines that don't match, and the file couldn't be drawn.

import { type FileDiffMetadata, parsePatchFiles, setLanguageOverride } from "@pierre/diffs";

import { syntaxLanguage } from "@/components/diff-review/diffReviewModel";

import { hashText } from "@/lib/textHash";

/**
 * Every file of `patch`, keyed by the patch's own text: the same text shares its highlighting,
 * other text never does. `scope` names what the text alone doesn't, such as the file a
 * suggestion's patch is shown as.
 */
export function patchFileDiffs(patch: string, scope = ""): FileDiffMetadata[] {
  return parsePatchFiles(patch, `patch:${scope}:${patch.length}:${hashText(patch)}`).flatMap(
    (parsed) => parsed.files,
  );
}

/**
 * One file's diff from its own patch, as the review renders a diff it computed itself; null
 * when the patch isn't exactly that file's, as a type change's two blocks aren't.
 */
export function filePatchDiff(path: string, patch: string, scope: string): FileDiffMetadata | null {
  const files = patchFileDiffs(patch, scope);
  if (files.length !== 1 || files[0].name !== path) return null;
  return setLanguageOverride(files[0], syntaxLanguage(path));
}
