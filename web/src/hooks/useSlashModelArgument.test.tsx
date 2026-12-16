// The /model argument list's keys and highlight: a typed query auto-highlights the first
// match, no query highlights nothing, ↑/↓ and Ctrl-N/P to move with wrap, ↵ to choose,
// ⇥ to fill, Esc until edited.

import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import { modelArgumentRows } from "@/lib/modelArgument";
import {
  useSlashModelArgument,
  type SlashModelKeyEvent,
  type UseSlashModelArgumentOptions,
} from "./useSlashModelArgument";

const rows = modelArgumentRows(
  [
    { id: "opus" },
    { id: "sonnet", displayName: "Sonnet 4.6" },
    { id: "claude-opus-x", displayName: "Opus" },
    { id: "muted-fable", displayName: "Fable" },
  ],
  { current: "opus", offersDefault: false },
);
const intent = { shouldPreferSendOverCompletion: false };

/** A keydown the composer could deliver; Enter/Tab/arrows carry their own key. */
function key(name: string, mods: Partial<SlashModelKeyEvent> = {}): SlashModelKeyEvent {
  return {
    key: name,
    code: name,
    altKey: false,
    ctrlKey: false,
    metaKey: false,
    shiftKey: false,
    defaultPrevented: false,
    preventDefault: vi.fn(),
    ...mods,
  };
}

function target(value: string, caret = value.length, end = caret): ComposerTextTarget {
  return { value, selectionStart: caret, selectionEnd: end } as unknown as ComposerTextTarget;
}

function stage(draft = "/model ") {
  const onChoose = vi.fn();
  const setText = vi.fn();
  const view = renderHook(
    (props: Pick<UseSlashModelArgumentOptions, "text" | "draftKey">) =>
      useSlashModelArgument({
        text: props.text,
        draftKey: props.draftKey,
        rows,
        allowOpen: true,
        onChoose,
        setText,
      }),
    { initialProps: { text: draft, draftKey: "a" } },
  );
  return { view, onChoose, setText };
}

it("opens on the command draft and filters the rows by the typed token", () => {
  const { view } = stage();
  expect(view.result.current.open).toBe(true);
  expect(view.result.current.rows.map((row) => row.value)).toEqual([
    "opus",
    "sonnet",
    "claude-opus-x",
    "muted-fable",
  ]);
  view.rerender({ text: "/model s", draftKey: "a" });
  expect(view.result.current.rows.map((row) => row.value)).toEqual([
    "sonnet",
    "opus",
    "claude-opus-x",
  ]);
});

it("stays closed and ignores keys while the gate is off", () => {
  const onChoose = vi.fn();
  const setText = vi.fn();
  const view = renderHook(
    (allowOpen: boolean) =>
      useSlashModelArgument({
        text: "/model ",
        draftKey: "a",
        rows,
        allowOpen,
        onChoose,
        setText,
      }),
    { initialProps: false },
  );
  expect(view.result.current.open).toBe(false);
  expect(view.result.current.handleKey(key("ArrowDown"), intent)).toBe(false);
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  expect(onChoose).not.toHaveBeenCalled();
  expect(setText).not.toHaveBeenCalled();
});

it("matches a single-token label and chooses the row's id", () => {
  const { view, onChoose } = stage("/model opus");
  // The exact id wins the auto-highlight over the exact label.
  expect(view.result.current.rows.map((row) => row.value)).toEqual(["opus", "claude-opus-x"]);
  expect(view.result.current.index).toBe(0);
  // Down reaches the label-matched row; Enter chooses its id.
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.index).toBe(1);
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(true);
  expect(onChoose).toHaveBeenCalledWith("claude-opus-x");
});

it("stays closed when the filter matches no row", () => {
  const { view, onChoose } = stage("/model ");
  view.rerender({ text: "/model gpt", draftKey: "a" });
  expect(view.result.current.open).toBe(false);
  expect(view.result.current.index).toBe(-1);
  const event = key("ArrowDown");
  expect(view.result.current.handleKey(event, intent)).toBe(false);
  expect(event.preventDefault).not.toHaveBeenCalled();
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  expect(onChoose).not.toHaveBeenCalled();
});

it("auto-highlights the first match for an exact or partial query, case-insensitively", () => {
  const { view } = stage("/model ");
  view.rerender({ text: "/model sonnet", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
  view.rerender({ text: "/model SONNET", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
  // A partial query highlights the best-ranked row, not only an exact match.
  view.rerender({ text: "/model son", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
  // An exact display label whose id differs also auto-highlights.
  view.rerender({ text: "/model FABLE", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
});

it("arrows and Ctrl-N/P move the highlight with wrap; modified arrows fall through", () => {
  const { view } = stage();
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.index).toBe(0);
  act(() => void view.result.current.handleKey(key("ArrowUp"), intent));
  expect(view.result.current.index).toBe(3);
  act(() => void view.result.current.handleKey(key("n", { ctrlKey: true, code: "KeyN" }), intent));
  expect(view.result.current.index).toBe(0);
  act(() => void view.result.current.handleKey(key("p", { ctrlKey: true, code: "KeyP" }), intent));
  expect(view.result.current.index).toBe(3);
  for (const mods of [{ shiftKey: true }, { metaKey: true }, { altKey: true }, { ctrlKey: true }]) {
    const event = key("ArrowDown", mods);
    expect(view.result.current.handleKey(event, intent)).toBe(false);
    expect(event.preventDefault).not.toHaveBeenCalled();
  }
});

it("Enter chooses the first filtered row without the arrows once a query is typed", () => {
  const { view, onChoose } = stage("/model op");
  expect(view.result.current.rows.map((row) => row.value)).toEqual(["opus", "claude-opus-x"]);
  expect(view.result.current.index).toBe(0);
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(true);
  expect(onChoose).toHaveBeenCalledWith("opus");
});

it("Enter falls through with no query until the arrows highlight a row", () => {
  const { view, onChoose } = stage("/model ");
  expect(view.result.current.index).toBe(-1);
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  expect(onChoose).not.toHaveBeenCalled();
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(true);
  expect(onChoose).toHaveBeenCalledWith("opus");
});

it("Tab fills the draft with the row's id without choosing", () => {
  const { view, onChoose, setText } = stage("/model s");
  expect(view.result.current.handleKey(key("Tab"), intent)).toBe(true);
  expect(setText).toHaveBeenCalledWith("/model sonnet");
  expect(onChoose).not.toHaveBeenCalled();
});

it("Tab falls through with nothing highlighted", () => {
  const { view, setText } = stage();
  const event = key("Tab");
  expect(view.result.current.handleKey(event, intent)).toBe(false);
  expect(event.preventDefault).not.toHaveBeenCalled();
  expect(setText).not.toHaveBeenCalled();
});

it("Esc dismisses the draft until it or the session changes", () => {
  const { view } = stage();
  act(() => void view.result.current.handleKey(key("Escape"), intent));
  expect(view.result.current.open).toBe(false);
  expect(view.result.current.handleKey(key("ArrowDown"), intent)).toBe(false);
  view.rerender({ text: "/model s", draftKey: "a" });
  expect(view.result.current.open).toBe(true);
  act(() => void view.result.current.handleKey(key("Escape"), intent));
  view.rerender({ text: "/model s", draftKey: "b" });
  expect(view.result.current.open).toBe(true);
});

it("a modified Esc never dismisses the list", () => {
  const { view } = stage();
  for (const mods of [{ shiftKey: true }, { metaKey: true }, { altKey: true }, { ctrlKey: true }]) {
    const event = key("Escape", mods);
    expect(view.result.current.handleKey(event, intent)).toBe(false);
    expect(event.preventDefault).not.toHaveBeenCalled();
  }
  const handled = key("Escape", { defaultPrevented: true });
  expect(view.result.current.handleKey(handled, intent)).toBe(false);
  expect(view.result.current.open).toBe(true);
});

it("the send chord falls through so the typed text sends", () => {
  const { view, onChoose, setText } = stage("/model s");
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  for (const name of ["Enter", "Tab"]) {
    const event = key(name);
    expect(view.result.current.handleKey(event, { shouldPreferSendOverCompletion: true })).toBe(
      false,
    );
    expect(event.preventDefault).not.toHaveBeenCalled();
  }
  expect(onChoose).not.toHaveBeenCalled();
  expect(setText).not.toHaveBeenCalled();
});

it("stays closed while the selection spans a range or sits mid-draft", () => {
  const { view } = stage("/model sonnet");
  expect(view.result.current.open).toBe(true);
  act(() => view.result.current.onSelectionChange(target("/model sonnet", 6)));
  expect(view.result.current.open).toBe(false);
  // A range reaching the end of the draft is still a range, not a collapsed caret.
  act(() => view.result.current.onSelectionChange(target("/model sonnet", 7, 13)));
  expect(view.result.current.open).toBe(false);
  // A reported collapsed caret at the end opens the list again.
  act(() => view.result.current.onSelectionChange(target("/model sonnet", 13, 13)));
  expect(view.result.current.open).toBe(true);
});
