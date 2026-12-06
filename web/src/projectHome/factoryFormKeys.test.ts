import type { KeyboardEvent } from "react";
import { describe, expect, it, vi } from "vitest";
import { submitOnCommandEnter } from "./factoryFormKeys";

/** A key press in a form's text box, recording whether it submitted the form. */
function press(key: Partial<KeyboardEvent<HTMLTextAreaElement>>, composing = false) {
  const requestSubmit = vi.fn();
  const preventDefault = vi.fn();
  submitOnCommandEnter({
    key: "Enter",
    metaKey: false,
    ctrlKey: true,
    altKey: false,
    shiftKey: false,
    repeat: false,
    nativeEvent: { isComposing: composing, keyCode: 13 },
    currentTarget: { form: { requestSubmit } },
    preventDefault,
    ...key,
  } as unknown as KeyboardEvent<HTMLTextAreaElement>);
  return {
    submitted: requestSubmit.mock.calls.length > 0,
    prevented: preventDefault.mock.calls.length > 0,
  };
}

describe("submitting a ticket form from the keyboard", () => {
  it("submits on Ctrl+Enter, and nothing else", () => {
    expect(press({})).toEqual({ submitted: true, prevented: true });
    expect(press({ ctrlKey: false })).toEqual({ submitted: false, prevented: false });
    expect(press({ shiftKey: true })).toEqual({ submitted: false, prevented: false });
    expect(press({ altKey: true })).toEqual({ submitted: false, prevented: false });
    // A held key repeats; only the first press submits.
    expect(press({ repeat: true })).toEqual({ submitted: false, prevented: false });
    expect(press({ key: "a" })).toEqual({ submitted: false, prevented: false });
  });

  it("leaves an Enter that ends an IME composition to the composition", () => {
    expect(press({}, true)).toEqual({ submitted: false, prevented: false });
  });
});
