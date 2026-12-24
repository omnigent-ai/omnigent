import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SlashCommandMenu } from "./SlashCommandMenu";

// Exercise the real virtualizer, which test-setup replaces with a render-everything pass-through.
vi.unmock("@tanstack/react-virtual");

const LIST_HEIGHT = 352;
const ENTRY_HEIGHT = 30;

const skills = Object.fromEntries(
  Array.from({ length: 1000 }, (_, i) => [`$skill-${i}`, `Skill number ${i}`]),
);

function mountedRows() {
  return screen.queryAllByTestId(/^slash-menu-item-/);
}

beforeEach(() => {
  // jsdom does no layout: give the scroller a viewport and every windowed entry a height.
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(LIST_HEIGHT);
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(600);
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(
    DOMRect.fromRect({ width: 600, height: ENTRY_HEIGHT }),
  );
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("mounts a window of a large skill catalog, not every skill", () => {
  render(
    <SlashCommandMenu
      query=""
      activeIndex={0}
      onSelect={vi.fn()}
      commands={skills}
      builtinNames={new Set()}
      skillsStatus="ready"
    />,
  );

  const rows = mountedRows();
  expect(rows.length).toBeGreaterThan(0);
  expect(rows.length).toBeLessThan(50);
  expect(screen.getByTestId("slash-menu-item-skill-0")).toHaveAttribute("data-active", "true");
  expect(screen.getByText("Skills")).toBeInTheDocument();
});

it("keeps the highlighted row mounted and scrolls to it outside the window", () => {
  const { rerender } = render(
    <SlashCommandMenu
      query=""
      activeIndex={0}
      onSelect={vi.fn()}
      commands={skills}
      builtinNames={new Set()}
      skillsStatus="ready"
    />,
  );
  expect(screen.queryByTestId("slash-menu-item-skill-999")).toBeNull();

  // ArrowUp from the first row wraps to the last one.
  rerender(
    <SlashCommandMenu
      query=""
      activeIndex={999}
      onSelect={vi.fn()}
      commands={skills}
      builtinNames={new Set()}
      skillsStatus="ready"
    />,
  );

  const last = screen.getByTestId("slash-menu-item-skill-999");
  expect(last).toHaveAttribute("data-active", "true");
  expect(Element.prototype.scrollIntoView).toHaveBeenCalledWith({ block: "nearest" });
  expect(mountedRows().length).toBeLessThan(50);
});
