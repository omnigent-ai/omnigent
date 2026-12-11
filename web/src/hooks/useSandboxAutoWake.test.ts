import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  canAutoWakeSandbox,
  requestSandboxWake,
  useSandboxAutoWake,
  useSandboxPrewarmOnTyping,
} from "./useSandboxAutoWake";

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

  it.each<[string, string, boolean, number]>([
    ["the open session that can wake", "a", true, 1],
    ["another session", "b", true, 0],
    ["a session that can't wake", "a", false, 0],
  ])("wakes on a view's request for %s", (_label, requested, canWake, wakes) => {
    const { wake, rerender } = renderAutoWake({ id: "a", canWake });
    act(() => requestSandboxWake(requested));
    expect(wake).toHaveBeenCalledTimes(wakes);
    // Becoming eligible later must not turn a rejected or foreign request into a passive wake.
    if (wakes === 0) {
      rerender({ id: "a", canWake: true });
      expect(wake).not.toHaveBeenCalled();
    }
  });

  it("wakes on a view's request for a session still loading once eligibility resolves", () => {
    const { wake, rerender } = renderAutoWake({ id: "a", canWake: null });
    act(() => requestSandboxWake("a"));
    expect(wake).not.toHaveBeenCalled();

    rerender({ id: "a", canWake: true });
    expect(wake).toHaveBeenCalledTimes(1);

    // Consumed intent must not fire again if the sandbox sleeps later.
    rerender({ id: "a", canWake: false });
    rerender({ id: "a", canWake: true });
    expect(wake).toHaveBeenCalledTimes(1);
  });

  it("drops a loading-time view request when eligibility resolves false", () => {
    const { wake, rerender } = renderAutoWake({ id: "a", canWake: null });
    act(() => requestSandboxWake("a"));
    expect(wake).not.toHaveBeenCalled();

    rerender({ id: "a", canWake: false });
    expect(wake).not.toHaveBeenCalled();

    rerender({ id: "a", canWake: true });
    expect(wake).not.toHaveBeenCalled();
  });

  it("isolates a loading-time view request to its session across navigation", () => {
    const { wake, rerender } = renderAutoWake({ id: "a", canWake: null });
    act(() => requestSandboxWake("a"));
    expect(wake).not.toHaveBeenCalled();

    // Navigating away discards pending intent for "a" and must not wake "b".
    rerender({ id: "b", canWake: true });
    expect(wake).not.toHaveBeenCalled();

    // Returning to "a" does not replay the discarded intent passively.
    rerender({ id: "a", canWake: true });
    expect(wake).not.toHaveBeenCalled();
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

describe("useSandboxPrewarmOnTyping", () => {
  /** The open session's auto-wake listener beside a composer's prewarm on typing. */
  function renderPrewarm(sessionId: string | null, canWake: boolean | null = true) {
    const wake = vi.fn();
    let draft = "";
    const hook = renderHook(
      ({ id, eligible }: { id: string | null; eligible: boolean | null }) => {
        useSandboxAutoWake(id ?? undefined, eligible, wake);
        return useSandboxPrewarmOnTyping(id, draft);
      },
      { initialProps: { id: sessionId, eligible: canWake } },
    );
    let props = { id: sessionId, eligible: canWake };
    /** Types `text` as the whole draft, as the composer's change handler reports it. */
    const type = (text: string) => {
      draft = text;
      hook.rerender(props);
      act(() => hook.result.current(text));
    };
    /** Sets the draft without typing, as a restore, recall, or send does. */
    const setDraft = (text: string) => {
      draft = text;
      hook.rerender(props);
    };
    const rerender = (next: { id: string | null; eligible: boolean | null }) => {
      props = next;
      hook.rerender(props);
    };
    return { wake, type, setDraft, rerender };
  }

  it("warms the sandbox once the typed prompt passes five characters", () => {
    const { wake, type } = renderPrewarm("a");
    for (const text of ["H", "Hello", "Hello ", "  Hello  "]) type(text);
    expect(wake).not.toHaveBeenCalled();

    type("Hello!");
    expect(wake).toHaveBeenCalledTimes(1);
  });

  it("asks once per draft, and again after the draft empties", () => {
    const { wake, type, setDraft } = renderPrewarm("a");
    type("Hello there");
    type("Hello there, agent");
    expect(wake).toHaveBeenCalledTimes(1);

    // A send clears the draft without typing; the next prompt can warm a sandbox that slept since.
    setDraft("");
    type("Next prompt");
    expect(wake).toHaveBeenCalledTimes(2);
  });

  it("leaves the sandbox asleep for a draft that is only restored or recalled", () => {
    const { wake, setDraft } = renderPrewarm("a");
    setDraft("An earlier prompt recalled into the composer");
    expect(wake).not.toHaveBeenCalled();
  });

  it.each(["/model", "/compact the transcript"])(
    "does not warm for the slash command %j",
    (text) => {
      const { wake, type } = renderPrewarm("a");
      type(text);
      expect(wake).not.toHaveBeenCalled();
    },
  );

  it("asks nothing without a server session behind the composer", () => {
    const { wake, type } = renderPrewarm(null);
    type("A prompt typed while the session is created");
    expect(wake).not.toHaveBeenCalled();
  });

  it("asks for each session whose draft passes the threshold", () => {
    const { wake, type, rerender } = renderPrewarm("a");
    type("Prompt for a");
    rerender({ id: "b", eligible: true });
    type("Prompt for b");
    expect(wake).toHaveBeenCalledTimes(2);
  });

  it("waits for eligibility to load, and leaves an ineligible sandbox alone", () => {
    const loading = renderPrewarm("a", null);
    loading.type("Hello there");
    expect(loading.wake).not.toHaveBeenCalled();
    loading.rerender({ id: "a", eligible: true });
    expect(loading.wake).toHaveBeenCalledTimes(1);
    cleanup();

    const ineligible = renderPrewarm("a", false);
    ineligible.type("Hello there");
    expect(ineligible.wake).not.toHaveBeenCalled();
  });
});
