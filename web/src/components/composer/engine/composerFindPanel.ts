// The composer's find bar: a field, previous and next, match case, and close. Styled with the
// app's theme tokens, so it follows light and dark. Replace, regexp and whole-word are left out.
import { EditorView, type Panel, type ViewUpdate } from "@codemirror/view";
import {
  SearchQuery,
  closeSearchPanel,
  findNext,
  findPrevious,
  getSearchQuery,
  setSearchQuery,
} from "@codemirror/search";

const UP = '<path d="m18 15-6-6-6 6"/>';
const DOWN = '<path d="m6 9 6 6 6-6"/>';
const CLOSE = '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>';

function iconButton(label: string, icon: string, onClick: () => void): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "cm-composer-find-button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icon}</svg>`;
  button.addEventListener("click", onClick);
  return button;
}

/** The find panel `search()` opens above the composer's text. */
export function composerFindPanel(view: EditorView): Panel {
  const field = document.createElement("input");
  field.type = "text";
  field.name = "search";
  field.placeholder = "Find";
  field.className = "cm-composer-find-field";
  field.setAttribute("aria-label", "Find");
  field.spellcheck = false;

  const setQuery = (patch: { search?: string; caseSensitive?: boolean }) => {
    const query = getSearchQuery(view.state);
    view.dispatch({
      effects: setSearchQuery.of(
        new SearchQuery({
          search: patch.search ?? query.search,
          caseSensitive: patch.caseSensitive ?? query.caseSensitive,
          literal: true,
        }),
      ),
    });
  };

  const caseButton = document.createElement("button");
  caseButton.type = "button";
  caseButton.className = "cm-composer-find-button cm-composer-find-case";
  caseButton.title = "Match case";
  caseButton.setAttribute("aria-label", "Match case");
  caseButton.textContent = "Aa";
  caseButton.addEventListener("click", () =>
    setQuery({ caseSensitive: !getSearchQuery(view.state).caseSensitive }),
  );

  // The field and the match-case toggle follow the editor's query, including one set by ⌘F.
  const sync = (update: ViewUpdate | null) => {
    const query = getSearchQuery(update ? update.state : view.state);
    if (field.value !== query.search) field.value = query.search;
    caseButton.setAttribute("aria-pressed", String(query.caseSensitive));
  };

  field.addEventListener("input", () => setQuery({ search: field.value }));
  field.addEventListener("keydown", (event) => {
    // Enter finds, and never reaches the composer, which would send the message.
    if (event.key === "Enter") {
      event.preventDefault();
      (event.shiftKey ? findPrevious : findNext)(view);
    } else if (event.key === "Escape") {
      event.preventDefault();
      closeSearchPanel(view);
      view.focus();
    }
  });

  const dom = document.createElement("div");
  dom.className = "cm-composer-find";
  dom.append(
    field,
    iconButton("Previous match", UP, () => findPrevious(view)),
    iconButton("Next match", DOWN, () => findNext(view)),
    caseButton,
    iconButton("Close find", CLOSE, () => {
      closeSearchPanel(view);
      view.focus();
    }),
  );

  return {
    dom,
    top: true,
    mount() {
      sync(null);
      field.focus();
      field.select();
    },
    update(update) {
      sync(update);
    },
  };
}

/** Panel colours come from the app's tokens, so the bar reads correctly in light and dark. */
export const composerFindTheme = EditorView.theme({
  // CodeMirror's base theme paints the top panel with a light border and grey background under
  // `&light` (specificity 0,3,0). Repeating the class matches that so this override wins.
  ".cm-panels.cm-panels": { backgroundColor: "transparent", color: "inherit" },
  ".cm-panels.cm-panels-top": { border: "none" },
  ".cm-composer-find": {
    display: "flex",
    alignItems: "center",
    gap: "4px",
    // About a third of the prompt, right-aligned; the floor keeps the field usable
    // beside the buttons, and the cap stops it growing on a wide panel.
    width: "clamp(15rem, 33%, 20rem)",
    margin: "0 0 6px auto",
    padding: "4px 6px",
    border: "1px solid var(--border)",
    borderRadius: "6px",
    backgroundColor: "var(--popover)",
    color: "var(--popover-foreground)",
    font: "inherit",
    fontSize: "12px",
  },
  ".cm-composer-find-field": {
    flex: "1 1 auto",
    minWidth: "0",
    height: "24px",
    padding: "0 6px",
    border: "1px solid var(--input)",
    borderRadius: "4px",
    backgroundColor: "var(--background)",
    color: "inherit",
    font: "inherit",
    outline: "none",
  },
  ".cm-composer-find-field:focus-visible": { borderColor: "var(--ring)" },
  ".cm-composer-find-button": {
    display: "inline-flex",
    flex: "none",
    alignItems: "center",
    justifyContent: "center",
    width: "24px",
    height: "24px",
    padding: "0",
    border: "0",
    borderRadius: "4px",
    backgroundColor: "transparent",
    color: "var(--muted-foreground)",
    font: "inherit",
    cursor: "pointer",
  },
  ".cm-composer-find-button:hover": {
    backgroundColor: "var(--accent)",
    color: "var(--accent-foreground)",
  },
  ".cm-composer-find-button:focus-visible": { outline: "1px solid var(--ring)" },
  ".cm-composer-find-case": { width: "auto", padding: "0 6px", fontSize: "12px" },
  ".cm-composer-find-case[aria-pressed='true']": {
    backgroundColor: "var(--accent)",
    color: "var(--accent-foreground)",
  },
});
