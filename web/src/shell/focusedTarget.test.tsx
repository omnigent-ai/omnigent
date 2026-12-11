// What ⌘K acts on while focus is in an element whose target can come and go, such as a chat PR
// link that's inert while its reply streams in.

import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { createFocusedTarget } from "./focusedTarget";

const channel = createFocusedTarget<{ name: string }>();

function Source({ target }: { target: { name: string } | null }) {
  const onFocus = channel.useFocusSource(target);
  return (
    <button type="button" onFocus={onFocus}>
      source
    </button>
  );
}

afterEach(() => {
  cleanup();
  channel.useStore.setState({ target: null, element: null });
});

describe("a focused element's target", () => {
  it("shows in place once it comes, with no new focus event, and goes again", () => {
    const { rerender } = render(<Source target={null} />);
    act(() => screen.getByRole("button").focus());
    expect(channel.useStore.getState().target).toBeNull();

    const named = { name: "the link" };
    rerender(<Source target={named} />);
    expect(channel.useStore.getState().target).toBe(named);

    rerender(<Source target={null} />);
    expect(channel.useStore.getState().target).toBeNull();
    rerender(<Source target={named} />);
    expect(channel.useStore.getState().target).toBe(named);
  });

  it("lets go once focus moves elsewhere, or the element unmounts", () => {
    const { rerender, unmount } = render(
      <>
        <Source target={{ name: "the link" }} />
        <input aria-label="elsewhere" />
      </>,
    );
    act(() => screen.getByRole("button").focus());
    expect(channel.useStore.getState().target).toEqual({ name: "the link" });
    act(() => screen.getByLabelText("elsewhere").focus());
    expect(channel.useStore.getState().target).toBeNull();
    // A target that comes later doesn't bring back an element focus has left.
    rerender(
      <>
        <Source target={{ name: "renamed" }} />
        <input aria-label="elsewhere" />
      </>,
    );
    expect(channel.useStore.getState().target).toBeNull();

    act(() => screen.getByRole("button").focus());
    unmount();
    expect(channel.useStore.getState().element).toBeNull();
  });
});
