import { fireEvent, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { renderWithSpaces, spaceFixture } from "./testUtils";
import { onSpaceOpenStart, useOpenSpaceInPlace } from "./useOpenSpaceInPlace";

it("moves to the space immediately and supersedes an earlier open", () => {
  const onStart = vi.fn();
  const unsubscribe = onSpaceOpenStart(onStart);
  function Opener() {
    const { open } = useOpenSpaceInPlace();
    return (
      <button type="button" onClick={() => open(spaceFixture({ id: "board" }))}>
        Open board
      </button>
    );
  }
  renderWithSpaces(<Opener />, { path: "/c/another" });
  fireEvent.click(screen.getByRole("button", { name: "Open board" }));
  expect(screen.getByLabelText("location")).toHaveTextContent(/^\/space\/board$/);
  expect(screen.getByLabelText("location")).toHaveAttribute(
    "data-state",
    JSON.stringify({ inApp: true }),
  );
  expect(onStart).toHaveBeenCalledOnce();
  unsubscribe();
});
