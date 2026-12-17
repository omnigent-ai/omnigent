import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FileEditedTime } from "./FileEditedTime";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("updates the age while the file row stays mounted", () => {
  const modifiedAt = 1_700_000_000;
  vi.useFakeTimers({ now: modifiedAt * 1000 });
  render(<FileEditedTime modifiedAt={modifiedAt} />);
  expect(screen.getByText("now")).toBeInTheDocument();

  act(() => vi.advanceTimersByTime(60_000));
  expect(screen.getByText("1m")).toBeInTheDocument();
});
