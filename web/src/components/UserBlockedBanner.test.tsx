import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { noteUserBlocked, resetRateLimitWindowForTests } from "@/lib/throttleWindow";
import { UserBlockedBanner } from "./UserBlockedBanner";

afterEach(() => {
  cleanup();
  resetRateLimitWindowForTests();
});

it("shows the server's message and a Reload once the page is blocked", () => {
  render(<UserBlockedBanner />);
  expect(screen.queryByRole("status")).toBeNull();

  act(() => noteUserBlocked("Paused by an administrator."));

  expect(screen.getByRole("status")).toHaveTextContent("Paused by an administrator.");
  expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
});
