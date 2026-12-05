import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { FileDiffIcon, GitCommitHorizontalIcon, MessagesSquareIcon } from "lucide-react";
import { beforeAll, beforeEach, describe, expect, it } from "vitest";

import { Tabs } from "@/components/ui/tabs";
import { resetFocusOriginForTests, trackFocusOrigin } from "@/lib/focusOrigin";

import {
  FoldingSectionTabs,
  type SectionTab,
  SectionTabs,
  type SectionTabsNarrow,
} from "./SectionTabs";

const TABS: SectionTab[] = [
  { id: "summary", label: "Overview", icon: MessagesSquareIcon },
  { id: "commits", label: "Commits", icon: GitCommitHorizontalIcon, count: 2 },
  { id: "changes", label: "Changes", icon: FileDiffIcon, count: 30, partial: true },
];

function renderTabs(narrow: SectionTabsNarrow) {
  render(
    <Tabs value="summary">
      <SectionTabs tabs={TABS} narrow={narrow} aria-label="Pull request" />
    </Tabs>,
  );
}

describe("SectionTabs", () => {
  it.each<SectionTabsNarrow>(["drop-icons", "drop-labels"])(
    "names each tab by its label and count, apart (%s)",
    (narrow) => {
      renderTabs(narrow);
      expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
        "Overview ",
        "Commits 2",
        "Changes 30+",
      ]);
      expect(screen.getByRole("tab", { name: "Overview" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "Commits 2" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "Changes 30+" })).toBeInTheDocument();
    },
  );
});

describe("FoldingSectionTabs' focus ring", () => {
  // As the app starts it.
  beforeAll(() => trackFocusOrigin());
  beforeEach(() => resetFocusOriginForTests());

  function renderNavigation(folded: boolean) {
    const view = (fold: boolean) => (
      <>
        <Tabs value="changes">
          <FoldingSectionTabs
            tabs={TABS}
            shown="changes"
            select={() => {}}
            folded={fold}
            label="Pull request"
            pickerLabel="Pull request section"
            className="navigation"
          />
        </Tabs>
        <button type="button">Elsewhere</button>
      </>
    );
    const rendered = render(view(folded));
    return {
      navigation: document.querySelector<HTMLElement>(".navigation")!,
      refold: (fold: boolean) => rendered.rerender(view(fold)),
    };
  }
  const pointerFocused = (navigation: HTMLElement) => "pointerFocus" in navigation.dataset;

  function clickFocus(element: HTMLElement) {
    fireEvent.pointerDown(element);
    act(() => element.focus());
  }

  it("draws none for a tab a pointer focused, through Escape, Enter and shortcuts", () => {
    const { navigation } = renderNavigation(false);
    const changes = screen.getByRole("tab", { name: "Changes 30+" });
    clickFocus(changes);
    expect(pointerFocused(navigation)).toBe(true);
    for (const init of [{ key: "Escape" }, { key: "Enter" }, { key: "F", ctrlKey: true }]) {
      fireEvent.keyDown(changes, init);
    }
    expect(pointerFocused(navigation)).toBe(true);
  });

  it("draws it once a key moves focus, and for focus the keyboard brings", () => {
    const { navigation } = renderNavigation(false);
    const changes = screen.getByRole("tab", { name: "Changes 30+" });
    clickFocus(changes);
    fireEvent.keyDown(changes, { key: "ArrowLeft" });
    expect(pointerFocused(navigation)).toBe(false);

    act(() => screen.getByRole("button", { name: "Elsewhere" }).focus());
    fireEvent.keyDown(document.body, { key: "Tab", shiftKey: true });
    act(() => changes.focus());
    expect(pointerFocused(navigation)).toBe(false);
  });

  it.each([
    ["Enter on a list row", { key: "Enter" }],
    ["a ⌘K command", { key: "k", metaKey: true }],
  ])("draws it for focus a key sends in after an earlier click: %s", (_label, init) => {
    const { navigation } = renderNavigation(false);
    const elsewhere = screen.getByRole("button", { name: "Elsewhere" });
    clickFocus(elsewhere);
    fireEvent.keyDown(elsewhere, init);
    // As opening a pull request or a section command focuses the section control.
    act(() => screen.getByRole("tab", { name: "Changes 30+" }).focus());
    expect(pointerFocused(navigation)).toBe(false);
  });

  it("draws none for focus a click sends in, as opening a list row by pointer does", () => {
    const { navigation } = renderNavigation(false);
    clickFocus(screen.getByRole("button", { name: "Elsewhere" }));
    act(() => screen.getByRole("tab", { name: "Changes 30+" }).focus());
    expect(pointerFocused(navigation)).toBe(true);
  });

  it("draws none once the tab the keyboard focused is clicked, through Escape", () => {
    const { navigation } = renderNavigation(false);
    const changes = screen.getByRole("tab", { name: "Changes 30+" });
    fireEvent.keyDown(document.body, { key: "Tab" });
    act(() => changes.focus());
    expect(pointerFocused(navigation)).toBe(false);
    // A click on the focused tab moves no focus, so no focus event can mark it.
    fireEvent.pointerDown(changes);
    fireEvent.keyDown(changes, { key: "Escape" });
    expect(pointerFocused(navigation)).toBe(true);
  });

  it("hands the picker to the keyboard once Enter opens its list, through Escape back", async () => {
    const { navigation } = renderNavigation(true);
    const picker = screen.getByRole("combobox", { name: "Pull request section" });
    clickFocus(picker);
    expect(pointerFocused(navigation)).toBe(true);
    // Enter moves focus into the portalled list, as keys that move focus do.
    fireEvent.keyDown(picker, { key: "Enter" });
    const option = await screen.findByRole("option", { name: /Changes/ });
    await waitFor(() => expect(document.activeElement).toBe(option));
    fireEvent.keyDown(option, { key: "Escape" });
    await waitFor(() => expect(document.activeElement).toBe(picker));
    expect(pointerFocused(navigation)).toBe(false);
  });

  it("forgets the pointer once focus leaves the sections", () => {
    const { navigation } = renderNavigation(false);
    clickFocus(screen.getByRole("tab", { name: "Overview" }));
    act(() => screen.getByRole("button", { name: "Elsewhere" }).focus());
    expect(pointerFocused(navigation)).toBe(false);
  });

  it("keeps the pointer's focus when the picker it focused unfolds into the tabs", () => {
    const { navigation, refold } = renderNavigation(true);
    clickFocus(screen.getByRole("combobox", { name: "Pull request section" }));
    // The full-screen shortcut widens the pane, and the picker gives way to the tabs.
    fireEvent.keyDown(document.body, { key: "F", ctrlKey: true, shiftKey: true });
    refold(false);
    expect(document.activeElement).toBe(screen.getByRole("tab", { name: "Changes 30+" }));
    expect(pointerFocused(navigation)).toBe(true);
  });
});
