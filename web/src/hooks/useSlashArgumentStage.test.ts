import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import type { ModelPickerRow } from "@/lib/modelPickerRows";
import { useSlashArgumentStage, type UseSlashArgumentStageOptions } from "./useSlashArgumentStage";

type CatalogRow = Extract<ModelPickerRow, { kind: "catalog" }>;
const row = (id: string, fields: Partial<CatalogRow> = {}): CatalogRow => ({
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
it("auto-highlights only the checked usable row on an empty filter, never a disabled or Retry row", () => {
  expect(stage().result.current.index).toBe(1);
  expect(
    stage({ rows: [row("one"), row("old", { checked: true, disabled: true })] }).result.current
      .index,
  ).toBe(-1);
  expect(stage({ rows: [row("one"), row("two")] }).result.current.index).toBe(-1);
  expect(stage({ rows: [], status: "error", retry: vi.fn() }).result.current.index).toBe(-1);
});
it("auto-highlights only an enabled exact ID or label, not a prefix", () => {
  const view = stage({
    rows: [row("one", { disabled: true }), row("one-more", { label: "Complete" })],
  });
  view.rerender({ text: "/model one", draftKey: "a" });
  expect(view.result.current.index).toBe(-1);
  view.rerender({ text: "/model one-more", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
  view.rerender({ text: "/model COMPLETE", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
});
it("resets navigation on draft edits even when the normalized filter stays the same", () => {
  const view = stage({ rows: [row("one"), row("one-more")] });
  view.rerender({ text: "/model one", draftKey: "a" });
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.index).toBe(1);
  view.rerender({ text: "/model one ", draftKey: "a" });
  expect(view.result.current.index).toBe(0);
});
it("stays closed while the input's selection spans a range", () => {
  const target = (start: number, end: number) =>
    ({
      value: "/model one",
      selectionStart: start,
      selectionEnd: end,
      focus: vi.fn(),
      setSelectionRange: vi.fn(),
    }) as unknown as ComposerTextTarget;
  const view = stage({ targetRef: { current: target(10, 10) } });
  view.rerender({ text: "/model one", draftKey: "a" });
  act(() => view.result.current.onSelectionChange(target(7, 10)));
  expect(view.result.current.open).toBe(false);
  act(() => view.result.current.onSelectionChange(target(10, 10)));
  expect(view.result.current.open).toBe(true);
});
it("a disabled checked selection lets Enter submit", () => {
  const onChoose = vi.fn();
  const view = stage({
    rows: [row("old", { checked: true, disabled: true })],
    onChoose,
  });
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  expect(onChoose).not.toHaveBeenCalled();
});
it("Retry runs only after an explicit move onto its row", () => {
  const retry = vi.fn();
  const onChoose = vi.fn();
  const view = stage({ rows: [], status: "error", retry, onChoose });
  act(() => void view.result.current.handleKey(key("Tab"), intent));
  expect(retry).not.toHaveBeenCalled();
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.handleKey(key("Tab"), intent)).toBe(true);
  expect(retry).not.toHaveBeenCalled();
  act(() => void view.result.current.handleKey(key("Enter"), intent));
  expect(retry).toHaveBeenCalledOnce();
  expect(onChoose).not.toHaveBeenCalled();
});
it("a stage locked after capture ignores choose and retry", () => {
  const retry = vi.fn();
  const onChoose = vi.fn();
  const props = {
    text: "/model ",
    draftKey: "a" as string | null,
    rows: [row("old")],
    status: "error" as const,
    retry,
    onChoose,
    allowOpen: true,
    targetRef: { current: null },
    setText: vi.fn(),
  };
  const view = renderHook((next: typeof props) => useSlashArgumentStage(next), {
    initialProps: props,
  });
  const { choose, retry: runRetry } = view.result.current;
  view.rerender({ ...props, allowOpen: false });
  choose(row("old"));
  runRetry();
  expect(retry).not.toHaveBeenCalled();
  expect(onChoose).not.toHaveBeenCalled();
});
it("only plain arrows and Ctrl-N/P navigate; send chord bypasses selection", () => {
  const view = stage();
  const before = view.result.current.index;
  for (const arrow of ["ArrowDown", "ArrowUp"])
    for (const modifier of [
      { shiftKey: true },
      { metaKey: true },
      { altKey: true },
      { ctrlKey: true },
    ])
      expect(view.result.current.handleKey(key(arrow, modifier), intent)).toBe(false);
  expect(view.result.current.index).toBe(before);
  act(() => void view.result.current.handleKey(key("n", { ctrlKey: true }), intent));
  expect(view.result.current.index).toBe(0);
  act(() => void view.result.current.handleKey(key("p", { ctrlKey: true }), intent));
  expect(view.result.current.index).toBe(1);
  expect(
    view.result.current.handleKey(key("Enter"), { shouldPreferSendOverCompletion: true }),
  ).toBe(false);
});
it("Tab fills only a catalog id Enter would apply unchanged, moves the caret and skips an unchanged completion", () => {
  const target = { value: "/model one", focus: vi.fn(), setSelectionRange: vi.fn() };
  const setText = vi.fn();
  const onChoose = vi.fn();
  const view = stage({
    rows: [row("one")],
    onChoose,
    targetRef: { current: target as unknown as ComposerTextTarget },
    setText,
  });
  view.rerender({ text: "/model on", draftKey: "a" });
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  act(() => void view.result.current.handleKey(key("Tab"), intent));
  expect(setText).toHaveBeenCalledWith("/model one");
  view.rerender({ text: "/model one", draftKey: "a" });
  expect(target.setSelectionRange).toHaveBeenCalledWith(10, 10);
  setText.mockClear();
  act(() => void view.result.current.handleKey(key("Tab"), intent));
  expect(setText).not.toHaveBeenCalled();
  expect(target.setSelectionRange).toHaveBeenCalledTimes(2);
  expect(onChoose).not.toHaveBeenCalled();
});
it.each([
  { name: "a multi-token id the handler would split", row: row("two words") },
  { name: "a row whose applied value differs from its id", row: row("primary", { value: null }) },
  { name: "a reset-keyword id the handler applies as a reset", row: row("off") },
  {
    name: "the synthetic Default row",
    row: {
      ...row("default", { value: null, checked: true }),
      kind: "default" as const,
      id: null,
    },
  },
])("Tab is a consumed no-op over $name", ({ row: noFillRow }) => {
  const setText = vi.fn();
  const view = stage({ rows: [noFillRow], setText });
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.index).toBe(0);
  expect(view.result.current.handleKey(key("Tab"), intent)).toBe(true);
  expect(setText).not.toHaveBeenCalled();
});
it("Enter consumes and reports the checked row so the app can complete it as current", () => {
  const onChoose = vi.fn();
  const view = stage({ onChoose });
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(true);
  expect(onChoose).toHaveBeenCalledWith(
    expect.objectContaining({ kind: "catalog", id: "two", checked: true }),
    "",
  );
});
it("leaves composing and already-handled keys to the input method", () => {
  const onChoose = vi.fn();
  const view = stage({ onChoose });
  const composing = { nativeEvent: { isComposing: true, keyCode: 229 } };
  expect(view.result.current.handleKey(key("Enter", composing), intent)).toBe(false);
  expect(view.result.current.handleKey(key("ArrowDown", composing), intent)).toBe(false);
  expect(view.result.current.index).toBe(1);
  expect(onChoose).not.toHaveBeenCalled();
  expect(view.result.current.handleKey(key("Enter", { defaultPrevented: true }), intent)).toBe(
    false,
  );
  expect(onChoose).not.toHaveBeenCalled();
});
it("leaves a reset-keyword filter to the handler until the user navigates onto a row", () => {
  const onChoose = vi.fn();
  const view = stage({ rows: [row("default")], onChoose });
  view.rerender({ text: "/model default", draftKey: "a" });
  expect(view.result.current.index).toBe(-1);
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(false);
  act(() => void view.result.current.handleKey(key("ArrowDown"), intent));
  expect(view.result.current.index).toBe(0);
  expect(view.result.current.handleKey(key("Enter"), intent)).toBe(true);
  expect(onChoose).toHaveBeenCalledWith(expect.objectContaining({ id: "default" }), "default");
});
it("Escape dismissal lasts only until the draft or session changes", () => {
  const view = stage({
    rows: [{ ...row("default", { value: null, checked: true }), kind: "default", id: null }],
  });
  act(() => void view.result.current.handleKey(key("Escape"), intent));
  expect(view.result.current.open).toBe(false);
  view.rerender({ text: "/model o", draftKey: "a" });
  expect(view.result.current.open).toBe(true);
  act(() => void view.result.current.handleKey(key("Escape"), intent));
  view.rerender({ text: "/model o", draftKey: "b" });
  expect(view.result.current.open).toBe(true);
});
