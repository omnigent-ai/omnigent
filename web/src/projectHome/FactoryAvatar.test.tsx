import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { FactoryAvatar } from "./FactoryAvatar";

afterEach(cleanup);

// The shared Avatar's `sm` rules outrank size classes, so the avatar must never carry it.
describe("FactoryAvatar", () => {
  it.each([
    ["the 20px default", undefined, "size-5"],
    ["a smaller requested size", "size-4", "size-4"],
    ["a larger requested size", "size-20", "size-20"],
  ])("draws %s", (_case, className, size) => {
    render(<FactoryAvatar name="Lee Park" className={className} />);
    const avatar = screen.getByTestId("factory-avatar");
    expect(avatar).not.toHaveAttribute("data-size", "sm");
    expect(avatar).toHaveClass(size);
    expect([...avatar.classList].filter((name) => /^size-/.test(name))).toEqual([size]);
    expect(avatar).toHaveTextContent("LP");
  });
});
