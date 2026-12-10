import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { canAutoWakeSandbox, requestSandboxWake, useSandboxAutoWake } from "./useSandboxAutoWake";

interface Props {
  id: string;
  canWake: boolean | null;
}

function renderAutoWake(initial: Props) {
  const wake = vi.fn();
  const hook = renderHook(({ id, canWake }: Props) => useSandboxAutoWake(id, canWake, wake), {
    initialProps: initial,
  });
  return { wake, ...hook };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("useSandboxAutoWake", () => {
  it("does not wake the sandbox merely from opening or viewing the session", () => {
    const { wake, rerender } = renderAutoWake({ id: "a", canWake: null });
    act(() => vi.advanceTimersByTime(60_000));
    rerender({ id: "a", canWake: true });
    act(() => vi.advanceTimersByTime(60_000));
    rerender({ id: "b", canWake: true });
    act(() => vi.advanceTimersByTime(60_000));
    expect(wake).not.toHaveBeenCalled();
  });

  it.each<[string, string, boolean | null, number]>([
    ["the open session that can wake", "a", true, 1],
    ["another session", "b", true, 0],
    ["a session that can't wake", "a", false, 0],
    ["a session still loading", "a", null, 0],
  ])("wakes on a view's request for %s", (_label, requested, canWake, wakes) => {
    const { wake } = renderAutoWake({ id: "a", canWake });
    act(() => requestSandboxWake(requested));
    expect(wake).toHaveBeenCalledTimes(wakes);
  });
});

describe("canAutoWakeSandbox", () => {
  const safe = { asleep: true, launching: false, canEdit: true, status: "idle" };

  it("wakes an idle, asleep session for someone who can edit it", () => {
    expect(canAutoWakeSandbox(safe)).toBe(true);
  });

  it.each<[string, Partial<typeof safe>]>([
    ["isn't asleep", { asleep: false }],
    ["is already launching", { launching: true }],
    ["the viewer can't edit", { canEdit: false }],
    ["is running a turn", { status: "running" }],
  ])("leaves a session that %s to its own controls", (_label, override) => {
    expect(canAutoWakeSandbox({ ...safe, ...override })).toBe(false);
  });
});
