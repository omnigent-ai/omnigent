// Quotes and comments cannot change tag scope; unfinished openers still hide following references.
const HTML_TOKEN =
  /<!--(?:-?>|[\s\S]*?(?:-->|$))|<(\/?)([a-z][a-z0-9-]*)(?=[\s/>])(?:(?:[^"'<>]|"[^"]*"|'[^']*')*>)?/gi;
const OPAQUE_TAGS = new Set(["a", "code", "pre", "kbd", "samp"]);

export function createOpaqueHtmlTracker() {
  const openTags = new Map<string, number>();
  return (node: { type: string; value?: string }): boolean => {
    if (node.type === "html" && typeof node.value === "string") {
      for (const [, closing, tagName] of node.value.matchAll(HTML_TOKEN)) {
        if (!tagName) continue;
        const name = tagName.toLowerCase();
        if (!OPAQUE_TAGS.has(name)) continue;
        const open = openTags.get(name) ?? 0;
        openTags.set(name, closing ? Math.max(0, open - 1) : open + 1);
      }
      return true;
    }
    return [...openTags.values()].some((open) => open > 0);
  };
}
