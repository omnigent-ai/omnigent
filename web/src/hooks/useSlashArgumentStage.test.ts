import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import type { ModelPickerRow } from "@/lib/modelPickerRows";
import { useSlashArgumentStage, type UseSlashArgumentStageOptions } from "./useSlashArgumentStage";

const row = (id: string, fields: Partial<ModelPickerRow> = {}): ModelPickerRow => ({
  key: id,
  kind: "catalog",
  id,
  value: id,
  label: id,
  checked: false,
  disabled: false,
  ...fields,
});
const intent = { shouldPreferSendOverCompletion: false };
const key = (name: string, extra = {}) => ({
  key: name,
  shiftKey: false,
  preventDefault: vi.fn(),
  ...extra,
});
function stage(overrides: Partial<UseSlashArgumentStageOptions> = {}) {
  return renderHook(
    ({ text, draftKey }) =>
      useSlashArgumentStage({
        text,
        draftKey,
        rows: [row("one"), row("two", { checked: true })],
        status: "ready",
        allowOpen: true,
        targetRef: { current: null },
        onChoose: vi.fn(),
        setText: vi.fn(),
        ...overrides,
      }),
    { initialProps: { text: "/model ", draftKey: "a" } },
  );
}
it("auto-highlights checked or first enabled rows, but never an unlisted checked row or Retry", () => {
  expect(stage().result.current.index).toBe(1);
  expect(
    stage({ rows: [row("one"), row("old", { checked: true, disabled: true })] }).result.current
      .index,
  ).toBe(-1);
  expect(stage({ rows: [row("one", { disabled: true }), row("two")] }).result.current.index).toBe(
    1,
  );
  expect(stage({ rows: [], status: "error", retry: vi.fn() }).result.current.index).toBe(-1);
});
it("filtering chooses best enabled match and changing filter resets explicit navigation", () => {
  const view = stage({ rows: [row("one", { disabled: true }), row("one-more")] });
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  view.rerender({ text: "/model one", draftKey: "a" });
  expect(view.result.current.index).toBe(1);
});
it("resets navigation on draft edits even when the normalized filter stays the same", () => {
  const view = stage({ rows: [row("one"), row("one-more")] });
  view.rerender({ text: "/model one", draftKey: "a" });
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.index).toBe(1);
  view.rerender({ text: "/model one ", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
});
it("disabled and absent selections let Enter submit; Retry runs only after navigation", () => {
  const retry = vi.fn();
  const choose = vi.fn();
  const view = stage({
    rows: [row("old", { checked: true, disabled: true })],
    status: "error",
    retry,
    onChoose: choose,
  });
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  act(() => void view.result.current.handleKey(key("Tab"), intent));
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.handleKey(key("Tab"), intent)).toBe(true);
  expect(retry).not.toHaveBeenCalled();
  act(() => void view.result.current.handleKey(key("Enter"), intent));
  expect(retry).toHaveBeenCalledOnce();
  expect(choose).not.toHaveBeenCalled();
});
it("only plain arrows and Ctrl-N/P navigate; send chord bypasses selection", () => {
  const view = stage();
  for (const modifier of [
    { shiftKey: true },
    { metaKey: true },
    { altKey: true },
    { ctrlKey: true },
  ])
    expect(view.result.current.handleKey(key("ArrowDown", modifier), intent)).toBe(false);
  act(() => void view.result.current.handleKey(key("n", { ctrlKey: true }), intent));
  expect(view.result.current.index).toBe(0);
  act(() => void view.result.current.handleKey(key("p", { ctrlKey: true }), intent));
  expect(view.result.current.index).toBe(1);
  expect(
    view.result.current.handleKey(key("Enter"), { shouldPreferSendOverCompletion: true }),
  ).toBe(false);
});
it("Tab fills the catalog id, moves the caret and handles an unchanged completion", () => {
  const target = { value: "/model one", focus: vi.fn(), setSelectionRange: vi.fn() };
  const setText = vi.fn();
  const view = stage({
    rows: [row("one", { value: null })],
    targetRef: { current: target as unknown as ComposerTextTarget },
    setText,
  });
  view.rerender({ text: "/model on", draftKey: "a" });
  act(() => void view.result.current.handleKey(key("Tab"), intent));
  expect(setText).toHaveBeenCalledWith("/model one");
  view.rerender({ text: "/model one", draftKey: "a" });
  expect(target.setSelectionRange).toHaveBeenCalledWith(10, 10);
  setText.mockClear();
  act(() => void view.result.current.handleKey(key("Tab"), intent));
  expect(setText).not.toHaveBeenCalled();
  expect(target.setSelectionRange).toHaveBeenCalledTimes(2);
});
it("Default Tab is a consumed no-op; Escape lasts only until draft or session changes", () => {
  const setText = vi.fn();
  const view = stage({
    rows: [row("default", { kind: "default", id: null, value: null, checked: true })],
    setText,
  });
  expect(view.result.current.handleKey(key("Tab"), intent)).toBe(true);
  expect(setText).not.toHaveBeenCalled();
  act(() => void view.result.current.handleKey(key("Escape"), intent));
  expect(view.result.current.open).toBe(false);
  view.rerender({ text: "/model o", draftKey: "a" });
  expect(view.result.current.open).toBe(true);
  act(() => void view.result.current.handleKey(key("Escape"), intent));
  view.rerender({ text: "/model o", draftKey: "b" });
  expect(view.result.current.open).toBe(true);
});
