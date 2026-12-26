// Only fences, backtick runs, dollar runs and escapes affect delimiter handling.
// Consume escaped backslashes and dollars in pairs before looking for TeX.
const MARKDOWN_TOKENS = /(?:^|\n) {0,3}(`{3,}|~{3,})|`+|\${2,}|\\[\\$]|(\\[()[\]])/g;

/**
 * LLMs often emit TeX delimiters (`\(...\)` and `\[...\]`), while remark-math
 * parses dollar delimiters. Convert both to `$$`, the only math delimiter the
 * renderer honours (single-dollar math is off, so prose dollars stay prose —
 * see `STREAMDOWN_PLUGINS`), but only where doing so is safe:
 *
 * - Not inside fenced or inline code, so code examples stay verbatim.
 * - Not inside an already `$$`-delimited math span, so a LaTeX line break
 *   (`\\[1em]`) inside `$$\begin{aligned}…\end{aligned}$$` isn't mistaken for a
 *   display-math opener and turned into `\$$1em]`.
 * - A literal `\\` or `\$` is copied verbatim so its trailing `\[`/`\(` isn't
 *   read as an explicit delimiter and an escaped dollar isn't re-toggled.
 *
 * `$$…$$` inside a paragraph stays inline math, so a converted `\(x\)` reads as
 * inline math and only a `$$` opening its own line renders as a display block.
 */
export function normalizeExplicitMathDelimiters(text: string): string {
  if (!text.includes("\\")) return text;

  let result = "";
  let literalStart = 0;
  // The marker (`` ``` `` / `~~~` run) that opened the current fenced block, or
  // "" when outside a fence. CommonMark closes a fence only with the same char
  // and a run at least as long, so a stray `~~~` inside a ``` block stays code.
  let openFence = "";
  // Length of the backtick run that opened the current inline-code span, or 0
  // when not in inline code. Tracking the run length lets a ``…`` span close
  // only on a matching-length run, so single backticks inside it don't leak.
  let inlineCodeTicks = 0;
  // Inside a pre-existing `$$…$$` span (toggled on each run of 2+ `$`).
  let inMath = false;

  for (const match of text.matchAll(MARKDOWN_TOKENS)) {
    const [token, fence, delimiter] = match;
    if (!inlineCodeTicks && fence) {
      if (!openFence) {
        openFence = fence;
      } else if (fence[0] === openFence[0] && fence.length >= openFence.length) {
        openFence = "";
      }
      continue;
    }
    if (openFence) continue;

    // At the start of a line a fence-length run can still close an inline span.
    const marker = fence ?? token;
    if (marker[0] === "`") {
      if (inlineCodeTicks === 0) {
        inlineCodeTicks = marker.length;
      } else if (marker.length === inlineCodeTicks) {
        inlineCodeTicks = 0;
      }
      continue;
    }
    if (inlineCodeTicks) continue;

    if (token[0] === "$") {
      inMath = !inMath;
    } else if (delimiter && !inMath) {
      result += text.slice(literalStart, match.index) + "$$";
      literalStart = match.index + delimiter.length;
    }
  }

  return literalStart === 0 ? text : result + text.slice(literalStart);
}
