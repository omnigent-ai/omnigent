import { readFileSync } from "node:fs";
import { parse } from "postcss";
import { describe, expect, it } from "vitest";

// The browser lays out the shell, which jsdom can't, so this checks the stylesheet rule.
describe("app shell overflow", () => {
  it("clips what its scroll areas don't, so a jump inside a panel can't scroll the page", () => {
    const overflow: string[] = [];
    parse(readFileSync("src/index.css", "utf8")).walkRules(".app-shell", (rule) => {
      rule.walkDecls("overflow", (declaration) => {
        overflow.push(declaration.value);
      });
    });
    // `clip`, not `hidden`: a hidden box is still a scroll container that scrollIntoView can move.
    expect(overflow).toEqual(["clip"]);
  });
});
