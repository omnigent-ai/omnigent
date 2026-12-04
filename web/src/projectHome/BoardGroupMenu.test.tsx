import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { BoardGroupMenu } from "./BoardGroupMenu";

describe("BoardGroupMenu", () => {
  it("keeps its name on hover when a narrow toolbar hides the label", () => {
    render(<BoardGroupMenu grouping="kind" onChange={vi.fn()} />);
    const trigger = screen.getByRole("button", { name: "Group: Kind" });
    expect(trigger).toHaveAttribute("title", "Group: Kind");
    expect(screen.getByText("Group: Kind")).toHaveClass("sm:@max-[72rem]/topbar:hidden");
  });
});
