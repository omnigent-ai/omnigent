import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { buildFixSessionPrompt, ComposerFixSessionChip } from "./ComposerFixSessionChip";

afterEach(cleanup);

describe("ComposerFixSessionChip", () => {
  it("renders nothing when not visible or when onFix is null", () => {
    const { container, rerender } = render(
      <ComposerFixSessionChip visible={false} onFix={() => {}} />,
    );
    expect(container.firstChild).toBeNull();

    rerender(<ComposerFixSessionChip visible onFix={null} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders the clickable Fix session chip and invokes onFix", () => {
    const onFix = vi.fn();
    render(<ComposerFixSessionChip visible onFix={onFix} />);

    const chip = screen.getByTestId("composer-fix-session-chip");
    expect(chip).toHaveTextContent("Fix session");
    expect(chip).not.toBeDisabled();

    fireEvent.click(chip);
    expect(onFix).toHaveBeenCalledTimes(1);
  });

  it("disables the button and shows a loading label while pending", () => {
    const onFix = vi.fn();
    render(<ComposerFixSessionChip visible pending onFix={onFix} />);

    const chip = screen.getByTestId("composer-fix-session-chip");
    expect(chip).toBeDisabled();
    expect(chip).toHaveTextContent("Fixing…");

    fireEvent.click(chip);
    expect(onFix).not.toHaveBeenCalled();
  });

  it("builds a troubleshooting prompt referencing the session id", () => {
    const prompt = buildFixSessionPrompt("conv_err_42");
    expect(prompt).toContain("conv_err_42");
    expect(prompt.toLowerCase()).toContain("error");
  });
});
