// Inline raw HTML surrounds sibling text nodes; self-closing anchors still open in browsers.
const HTML_OPAQUE_TAG = /<(\/?)(a|code|pre|kbd|samp)(?=[\s/>])/gi;

export function createOpaqueHtmlTracker() {
  const openTags = new Map<string, number>();
  return (node: { type: string; value?: string }): boolean => {
    if (node.type === "html" && typeof node.value === "string") {
      for (const [, closing, tagName] of node.value.matchAll(HTML_OPAQUE_TAG)) {
        const name = tagName.toLowerCase();
        const open = openTags.get(name) ?? 0;
        openTags.set(name, closing ? Math.max(0, open - 1) : open + 1);
      }
      return true;
    }
    return [...openTags.values()].some((open) => open > 0);
  };
}
