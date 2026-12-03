import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ComposerTextTarget } from "@/components/composer/engine/composerInput";
import { useSlashArgumentStage, type UseSlashArgumentStageOptions } from "./useSlashArgumentStage";

const choices = {
  "/model": { options: [{ value: "opus", label: "Opus" }], status: "ready" as const },
};
const escape = { key: "Escape", shiftKey: false, preventDefault: () => {} };
const intent = { shouldPreferSendOverCompletion: false };

function renderStage(
  initial: { text: string; draftKey: string },
  overrides: Partial<Omit<UseSlashArgumentStageOptions, "text" | "draftKey">> = {},
) {
  return renderHook(
    ({ text, draftKey }: { text: string; draftKey: string }) =>
      useSlashArgumentStage({
        text,
        draftKey,
        choices,
        allowOpen: true,
        targetRef: { current: null },
        onChoose: vi.fn(),
        setText: vi.fn(),
        ...overrides,
      }),
    { initialProps: initial },
  );
}

describe("useSlashArgumentStage", () => {
  it("keeps a dismissal to the session it happened in", () => {
    const stage = renderStage({ text: "/model ", draftKey: "session-a" });
    act(() => void stage.result.current.handleKey(escape, intent));
    expect(stage.result.current.open).toBe(false);

    stage.rerender({ text: "/model ", draftKey: "session-b" });

    expect(stage.result.current.open).toBe(true);
  });

  it("stays dismissed for the same draft until it changes", () => {
    const stage = renderStage({ text: "/model ", draftKey: "session-a" });
    act(() => void stage.result.current.handleKey(escape, intent));
    stage.rerender({ text: "/model ", draftKey: "session-a" });
    expect(stage.result.current.open).toBe(false);
    stage.rerender({ text: "/model o", draftKey: "session-a" });
    expect(stage.result.current.open).toBe(true);
  });
});

describe("useSlashArgumentStage's highlight", () => {
  it("starts on the current choice with no filter, and on the best match once filtering", () => {
    const models = {
      "/model": {
        options: [
          { value: "opus", label: "Opus" },
          { value: "sonnet", label: "Sonnet", current: true },
        ],
        status: "ready" as const,
      },
    };
    const stage = renderStage({ text: "/model ", draftKey: "session-a" }, { choices: models });
    expect(stage.result.current.index).toBe(1);
    stage.rerender({ text: "/model o", draftKey: "session-a" });
    expect(stage.result.current.stage?.options[stage.result.current.index]?.value).toBe("opus");
  });
});

describe("useSlashArgumentStage's keys", () => {
  const two = {
    "/model": {
      options: [
        { value: "opus", label: "Opus" },
        { value: "opus-long", label: "Opus Long" },
      ],
      status: "ready" as const,
    },
  };
  const key = (name: string) => ({ key: name, shiftKey: false, preventDefault: () => {} });

  it("forgets a moved highlight once the filter changes, so an exact id wins", () => {
    const onChoose = vi.fn();
    const stage = renderStage(
      { text: "/model ", draftKey: "session-a" },
      { choices: two, onChoose },
    );
    act(() => void stage.result.current.handleKey(key("ArrowDown"), intent));
    stage.rerender({ text: "/model opus", draftKey: "session-a" });
    act(() => void stage.result.current.handleKey(key("Enter"), intent));
    expect(onChoose).toHaveBeenCalledWith("/model", "opus");
  });

  it.each([
    { key: "ArrowDown", metaKey: true },
    { key: "ArrowUp", metaKey: true },
    { key: "ArrowDown", ctrlKey: true },
    { key: "ArrowUp", ctrlKey: true },
    { key: "ArrowDown", altKey: true },
    { key: "ArrowUp", altKey: true },
    { key: "ArrowDown", shiftKey: true },
    { key: "ArrowUp", shiftKey: true },
  ])("leaves modified arrows to the input: %o", (modified) => {
    const stage = renderStage({ text: "/model ", draftKey: "session-a" });
    const preventDefault = vi.fn();
    expect(
      stage.result.current.handleKey({ shiftKey: false, ...modified, preventDefault }, intent),
    ).toBe(false);
    expect(preventDefault).not.toHaveBeenCalled();
  });

  it("highlights a disabled current row without applying or filling it", () => {
    const onChoose = vi.fn();
    const setText = vi.fn();
    const current = { value: "retired", label: "retired (current)", current: true, disabled: true };
    const stage = renderStage(
      { text: "/model ", draftKey: "session-a" },
      {
        choices: {
          "/model": { options: [{ value: "opus", label: "Opus" }, current], status: "ready" },
        },
        onChoose,
        setText,
      },
    );
    expect(stage.result.current.index).toBe(1);
    const enter = { ...key("Enter"), preventDefault: vi.fn() };
    const tab = { ...key("Tab"), preventDefault: vi.fn() };
    act(() => {
      stage.result.current.choose(current);
      expect(stage.result.current.handleKey(enter, intent)).toBe(false);
      expect(stage.result.current.handleKey(tab, intent)).toBe(true);
    });
    expect(enter.preventDefault).not.toHaveBeenCalled();
    expect(tab.preventDefault).toHaveBeenCalledOnce();
    expect(onChoose).not.toHaveBeenCalled();
    expect(setText).not.toHaveBeenCalled();
    expect(stage.result.current.handleKey({ ...key("Tab"), shiftKey: true }, intent)).toBe(false);
    act(() => void stage.result.current.handleKey(key("ArrowDown"), intent));
    expect(stage.result.current.index).toBe(0);
    act(() => void stage.result.current.handleKey(key("Enter"), intent));
    expect(onChoose).toHaveBeenCalledWith("/model", "opus");
  });

  it("places the caret immediately when Tab completes the same text", () => {
    const target = { value: "/model opus", focus: vi.fn(), setSelectionRange: vi.fn() };
    const setText = vi.fn();
    const stage = renderStage(
      { text: target.value, draftKey: "session-a" },
      {
        targetRef: { current: target as unknown as ComposerTextTarget },
        setText,
      },
    );
    act(() => void stage.result.current.handleKey(key("Tab"), intent));
    expect(setText).not.toHaveBeenCalled();
    expect(target.focus).toHaveBeenCalledOnce();
    expect(target.setSelectionRange).toHaveBeenCalledExactlyOnceWith(
      target.value.length,
      target.value.length,
    );

    target.value = "/model op";
    stage.rerender({ text: target.value, draftKey: "session-a" });
    target.value = "/model opus";
    stage.rerender({ text: target.value, draftKey: "session-a" });
    expect(target.focus).toHaveBeenCalledOnce();
    expect(target.setSelectionRange).toHaveBeenCalledOnce();
  });

  it("applies and completes a row's mapped value while matching its catalog id", () => {
    const onChoose = vi.fn();
    const setText = vi.fn();
    const stage = renderStage(
      { text: "/model pri", draftKey: "session-a" },
      {
        choices: {
          "/model": {
            options: [{ value: "primary", applyValue: "default", label: "Primary" }],
            status: "ready",
          },
        },
        onChoose,
        setText,
      },
    );
    act(() => {
      stage.result.current.handleKey(key("Tab"), intent);
      stage.result.current.handleKey(key("Enter"), intent);
    });
    expect(setText).toHaveBeenCalledWith("/model default");
    expect(onChoose).toHaveBeenCalledWith("/model", "default");
  });

  it("holds readline navigation when there are no rows", () => {
    const stage = renderStage(
      { text: "/model custom", draftKey: "session-a" },
      {
        choices: { "/model": { options: [], status: "ready" } },
      },
    );
    const preventDefault = vi.fn();
    expect(
      stage.result.current.handleKey(
        { key: "p", ctrlKey: true, shiftKey: false, preventDefault },
        intent,
      ),
    ).toBe(true);
    expect(preventDefault).toHaveBeenCalledOnce();
  });

  it("makes Retry the row ↵ runs when loading failed", () => {
    const retry = vi.fn();
    const stage = renderStage(
      { text: "/model ", draftKey: "session-a" },
      {
        choices: { "/model": { options: [], status: "error", retry } },
      },
    );
    expect(stage.result.current.index).toBe(0);
    const tab = { ...key("Tab"), preventDefault: vi.fn() };
    expect(stage.result.current.handleKey(tab, intent)).toBe(true);
    expect(tab.preventDefault).toHaveBeenCalledOnce();
    expect(retry).not.toHaveBeenCalled();
    act(() => void stage.result.current.handleKey(key("Enter"), intent));
    expect(retry).toHaveBeenCalledOnce();
  });
});

describe("useSlashArgumentStage's Retry row", () => {
  const key = (name: string) => ({ key: name, shiftKey: false, preventDefault: () => {} });
  const DEFAULT = { value: "default", label: "Default", current: true };
  function renderRetry(retry = vi.fn()) {
    const hook = renderHook(
      ({ status }: { status: "error" | "loading" | "ready" }) =>
        useSlashArgumentStage({
          text: "/model ",
          draftKey: "session-a",
          choices: { "/model": { options: [DEFAULT], status, retry } },
          allowOpen: true,
          targetRef: { current: null },
          onChoose: vi.fn(),
          setText: vi.fn(),
        }),
      { initialProps: { status: "error" as "error" | "loading" | "ready" } },
    );
    return { hook, retry };
  }

  it.each(["loading", "ready"] as const)(
    "moves the highlight back to a real row when Retry goes away (%s)",
    (next) => {
      const { hook } = renderRetry();
      act(() => void hook.result.current.handleKey(key("ArrowDown"), intent));
      expect(hook.result.current.index).toBe(hook.result.current.retryIndex);

      hook.rerender({ status: next });

      expect(hook.result.current.retryIndex).toBe(-1);
      expect(hook.result.current.index).toBe(0);
      expect(hook.result.current.stage?.options[hook.result.current.index]?.value).toBe("default");
    },
  );

  it("starts on the best row again when a failed load shows Retry once more", () => {
    const { hook } = renderRetry();
    act(() => void hook.result.current.handleKey(key("ArrowDown"), intent));
    hook.rerender({ status: "loading" });
    hook.rerender({ status: "error" });
    expect(hook.result.current.index).toBe(0);
  });

  it("lets the preferred send chord through instead of retrying", () => {
    const { hook, retry } = renderRetry();
    act(() => void hook.result.current.handleKey(key("ArrowDown"), intent));
    let consumed = true;
    act(() => {
      consumed = hook.result.current.handleKey(key("Enter"), {
        shouldPreferSendOverCompletion: true,
      });
    });
    expect(consumed).toBe(false);
    expect(retry).not.toHaveBeenCalled();
  });
});
