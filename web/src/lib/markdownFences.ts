// Fenced code blocks in Markdown text, found as CommonMark finds them.

// Up to three spaces of indent; a tab counts as four columns, so it never does.
const FENCE_LINE = /^( {0,3})(`{3,}|~{3,})(.*)/;

/** A fenced code block with its closing fence. */
export interface CodeFence {
  /** The info string's first word, lowercased, as the block's code element names it. */
  language: string;
  /** The lines between the fences, less the opening fence's indent. */
  body: string;
  /** Whether only blank lines follow the closing fence. */
  endsText: boolean;
}

/**
 * The text's closed fenced blocks in order, and whether it ends inside one. A closing fence
 * repeats the opening character at least as many times, with only whitespace after it.
 */
export function scanCodeFences(text: string): { fences: CodeFence[]; open: boolean } {
  const lines = text.split("\n");
  const fences: CodeFence[] = [];
  let lastClose = -1;
  let open: { fence: string; indent: number; language: string; start: number } | null = null;
  for (const [index, line] of lines.entries()) {
    const [, indent = "", fence, rest = ""] = FENCE_LINE.exec(line) ?? [];
    if (fence === undefined) continue;
    if (open === null) {
      const language = rest.trim().split(/\s/, 1)[0]?.toLowerCase() ?? "";
      open = { fence, indent: indent.length, language, start: index };
      continue;
    }
    if (fence[0] !== open.fence[0] || fence.length < open.fence.length || rest.trim() !== "")
      continue;
    const { indent: openIndent, language, start } = open;
    const body = lines.slice(start + 1, index).map((content) => dedent(content, openIndent));
    fences.push({ language, body: body.join("\n"), endsText: false });
    lastClose = index;
    open = null;
  }
  const last = fences.at(-1);
  if (last && lines.slice(lastClose + 1).every((content) => content.trim() === ""))
    last.endsText = true;
  return { fences, open: open !== null };
}

/** Whether the text ends inside a code fence. */
export function hasOpenCodeFence(text: string): boolean {
  return scanCodeFences(text).open;
}

function dedent(line: string, indent: number): string {
  let start = 0;
  while (start < indent && line[start] === " ") start++;
  return line.slice(start);
}
