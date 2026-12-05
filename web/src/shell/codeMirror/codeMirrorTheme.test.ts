import { afterEach, describe, expect, it } from "vitest";
import { EditorView } from "@codemirror/view";
import { codeMirrorViewerTheme } from "./codeMirrorTheme";

function injectedRules(): CSSStyleRule[] {
  const sheets = [...(document.adoptedStyleSheets ?? []), ...document.styleSheets];
  return sheets.flatMap((sheet) =>
    [...sheet.cssRules].filter((rule): rule is CSSStyleRule => rule instanceof CSSStyleRule),
  );
}

describe("codeMirrorViewerTheme", () => {
  let view: EditorView | null = null;
  afterEach(() => {
    view?.destroy();
    view = null;
  });

  // jsdom has no cascade for :focus-visible, so this pins the injected rule itself.
  it("keeps the app's focus ring off the file's content", () => {
    view = new EditorView({
      doc: "line",
      extensions: [codeMirrorViewerTheme],
      parent: document.body,
    });
    const editorClasses = new Set(view.dom.classList);
    const focusRule = injectedRules().find((rule) => {
      const [scope, target] = rule.selectorText.split(" ");
      return editorClasses.has(scope.slice(1)) && target === ".cm-content:focus-visible";
    });
    expect(focusRule?.style.outline).toBe("none");
  });
});
