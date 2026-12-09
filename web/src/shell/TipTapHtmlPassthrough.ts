// Byte-preserving passthrough for raw HTML blocks in markdown files.
//
// Without this, @tiptap/markdown drops any block-level HTML it can't map
// into the schema: `<details>` / `<summary>` wrappers, `<!-- comments -->`,
// and `<div align="center">` wrappers all silently vanish from the file on
// the first save after an edit. GitHub keeps raw HTML blocks verbatim.
//
// This node claims block-level `html` tokens at parse time, stores the raw
// source in an attr, and serialises it back byte-for-byte. Rendering is
// deliberately conservative — the raw HTML is never injected into the DOM
// (a shared session could otherwise smuggle active content through a
// workspace file). Instead the block shows only its visible text; blocks
// without any (comments, bare wrapper tags) render as a zero-height placeholder.
//
// One deliberate exception: blocks containing `<img` are NOT claimed — they
// fall through to the default HTML parsing so images keep rendering through
// the workspace-aware image pipeline (at the cost of losing the surrounding
// wrapper markup, e.g. a `<p align="center">` around a hero image).

import { Node, type MarkdownParseResult } from "@tiptap/core";

/** Matches a block whose raw HTML includes an <img …> tag (any case). */
const CONTAINS_IMG = /<img[\s>]/i;

/** Elements whose content a browser does not show as page text. */
const NON_TEXT_ELEMENTS = new Set(["NOSCRIPT", "SCRIPT", "STYLE", "TITLE"]);

/** Elements a browser lays out on their own line. */
const LINE_ELEMENTS = new Set([
  ...["ADDRESS", "ARTICLE", "ASIDE", "BLOCKQUOTE", "CENTER", "DD", "DETAILS", "DIV", "DL", "DT"],
  ...["FIGCAPTION", "FIGURE", "FOOTER", "H1", "H2", "H3", "H4", "H5", "H6", "HEADER", "HR"],
  ...["LI", "OL", "P", "PRE", "SECTION", "SUMMARY", "TABLE", "TR", "UL"],
]);

interface VisibleLine {
  text: string;
  summary: boolean;
}

/** The text a browser would show for raw HTML, parsed in an inert document. */
function visibleHtmlLines(raw: string): VisibleLine[] {
  const lines: VisibleLine[] = [];
  let pending = "";
  let pendingIsSummary = false;
  let pendingIsPre = false;
  const endLine = () => {
    // Preformatted lines keep their indentation; other text collapses like HTML.
    const text = pendingIsPre ? pending.trimEnd() : pending.replace(/\s+/g, " ").trim();
    if (text.trim()) lines.push({ text, summary: pendingIsSummary });
    pending = "";
    pendingIsSummary = false;
    pendingIsPre = false;
  };
  const visit = (node: ChildNode, inSummary: boolean, inPre: boolean) => {
    if (node instanceof Text) {
      (inPre ? node.data.split("\n") : [node.data]).forEach((part, index) => {
        if (index > 0) endLine();
        pending += part;
        pendingIsSummary ||= inSummary;
        pendingIsPre ||= inPre;
      });
      return;
    }
    if (!(node instanceof Element) || NON_TEXT_ELEMENTS.has(node.tagName)) return;
    if (node.hasAttribute("hidden")) return;
    const ownLine = LINE_ELEMENTS.has(node.tagName);
    if (ownLine || node.tagName === "BR") endLine();
    if (node.tagName === "TD" || node.tagName === "TH") pending += " ";
    const childrenInSummary = inSummary || node.tagName === "SUMMARY";
    const childrenInPre = inPre || node.tagName === "PRE";
    node.childNodes.forEach((child) => visit(child, childrenInSummary, childrenInPre));
    if (ownLine) endLine();
  };
  new DOMParser()
    .parseFromString(raw, "text/html")
    .body.childNodes.forEach((child) => visit(child, false, false));
  endLine();
  return lines;
}

export const HtmlPassthrough = Node.create({
  name: "htmlPassthrough",
  group: "block",
  atom: true,
  // Raw blocks are workspace bytes, not editable rich content — selectable
  // (so they can be deleted) but with no editable interior.
  selectable: true,

  addAttributes() {
    return {
      // The exact source bytes of the HTML block, trailing newlines trimmed
      // (the serialiser re-joins blocks with blank lines).
      raw: { default: "", rendered: false },
    };
  },

  parseHTML() {
    // Never created from pasted HTML — only from markdown parse below.
    return [];
  },

  renderHTML({ node }) {
    const lines = visibleHtmlLines(node.attrs.raw ?? "");
    if (lines.length === 0) {
      return ["div", { "data-html-passthrough": "hidden", class: "md-html-passthrough-hidden" }];
    }
    return [
      "div",
      { "data-html-passthrough": "text", class: "md-html-passthrough-text" },
      // Text only — the raw HTML itself is never injected.
      ...lines.map((line) =>
        line.summary
          ? ["div", { class: "md-html-passthrough-summary" }, `▸ ${line.text}`]
          : ["div", {}, line.text],
      ),
    ];
  },

  parseMarkdown: (token, helpers) => {
    const raw = (token.raw ?? token.text ?? "").toString();
    // Image-bearing blocks fall through so they render via the image
    // extension. The runtime treats a falsy parse result as "decline, try
    // the next handler / default HTML parse", but the upstream type doesn't
    // model declining — hence the cast.
    if (CONTAINS_IMG.test(raw)) return null as unknown as MarkdownParseResult;
    return helpers.createNode("htmlPassthrough", { raw: raw.replace(/\n+$/, "") }, []);
  },
  markdownTokenName: "html",

  renderMarkdown: (node) => (node.attrs?.raw as string | undefined) ?? "",
});
