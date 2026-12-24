// Guards web JavaScript and TypeScript sources against lookbehinds that Safari 15 can't parse.
// @vitest-environment node
import { expect, it } from "vitest";

const sources = import.meta.glob(
  ["/src/**/*.{ts,tsx,js,jsx,mjs,cjs,mts,cts}", "!/src/**/*.test.*", "!/src/**/*.spec.*"],
  {
    query: "?raw",
    import: "default",
    eager: true,
  },
) as Record<string, string>;

it("keeps non-test sources free of lookbehind literals and RegExp strings", () => {
  expect(Object.keys(sources)).toEqual(
    expect.arrayContaining([
      "/src/lib/ticketUpdateMessage.ts",
      "/src/components/blocks/ChatMarkdown.tsx",
      "/src/components/diff-review/fullTextMatchesPatch.ts",
      "/src/shell/commentSelectionHandoff.ts",
      "/src/shell/codeMirror/plainTextMatches.ts",
    ]),
  );
  for (const [file, source] of Object.entries(sources)) {
    expect(source, file).not.toMatch(/\(\?<[=!]/);
  }
});
