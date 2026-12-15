import { splitWorkspaceFileCitation } from "@/components/ai-elements/streamdown-security";
import { looksLikeWorkspaceFilePath } from "@/hooks/useWorkspaceChangedFiles";

/** A path under the pointer in plain output; links and inline code carry their own paths. */
export function outputFilePathAtOffset(text: string, offset: number): string | null {
  if (offset < 0 || offset > text.length) return null;
  const lineStart = text.lastIndexOf("\n", Math.max(0, offset - 1)) + 1;
  const lineEnd = text.indexOf("\n", offset);
  const line = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);
  for (const match of line.matchAll(/`[^`\n]+`|"[^"\n]+"|'[^'\n]+'/g)) {
    const start = lineStart + match.index;
    if (offset > start && offset < start + match[0].length) {
      const quoted = match[0].slice(1, -1);
      if (isOutputFilePath(quoted)) return quoted;
    }
  }
  const boundary = /[\s`"'<>()[\]{},;]/;
  let start = offset;
  let end = offset;
  while (start > 0 && !boundary.test(text[start - 1])) start--;
  while (end < text.length && !boundary.test(text[end])) end++;
  const candidate = text.slice(start, end).replace(/[.:]+$/, "");
  return isOutputFilePath(candidate) ? candidate : null;
}

function isOutputFilePath(text: string): boolean {
  if (!text || text.includes("://")) return false;
  const { path } = splitWorkspaceFileCitation(text);
  return (
    looksLikeWorkspaceFilePath(path) ||
    path.startsWith("/") ||
    path.startsWith("~/") ||
    /^(?:\.[\w.-]+|[\w-][\w.-]*\.[A-Za-z][\w-]*)$/.test(path)
  );
}
