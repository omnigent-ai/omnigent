import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { NewWorkflowDialog, type NewWorkflowDialogProps } from "./NewWorkflowDialog";

function renderDialog(props: Partial<NewWorkflowDialogProps> = {}) {
  const handlers = { onOpenChange: vi.fn(), onCreate: vi.fn() };
  const result = render(<NewWorkflowDialog open {...handlers} {...props} />);
  return { ...handlers, ...result };
}

const name = () => screen.getByTestId("new-workflow-name");
const description = () => screen.getByTestId("new-workflow-description");
const next = () => screen.getByTestId("new-workflow-next");
const descriptionCount = () => screen.getByTestId("new-workflow-description-count");

describe("NewWorkflowDialog", () => {
  afterEach(cleanup);

  it("asks for a name and what the workflow should do", async () => {
    const { onCreate, onOpenChange } = renderDialog();

    expect(screen.getByRole("dialog", { name: "New workflow" })).toBeInTheDocument();
    expect(next()).toBeDisabled();
    fireEvent.change(name(), { target: { value: "  Fix flaky tests  " } });
    expect(next()).toBeDisabled();
    fireEvent.change(description(), { target: { value: " Rerun the suite and file issues " } });
    fireEvent.click(next());

    expect(onCreate).toHaveBeenCalledWith({
      name: "Fix flaky tests",
      description: "Rerun the suite and file issues",
    });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  it("moves on from Cmd+Enter in the description", () => {
    const { onCreate } = renderDialog();

    fireEvent.change(name(), { target: { value: "Fix flaky tests" } });
    fireEvent.change(description(), { target: { value: "Rerun the suite" } });
    fireEvent.keyDown(description(), { key: "Enter", metaKey: true });

    expect(onCreate).toHaveBeenCalledWith({
      name: "Fix flaky tests",
      description: "Rerun the suite",
    });
  });

  it("blocks a name the user already uses", () => {
    const { onCreate } = renderDialog({ takenNames: ["Fix flaky tests"] });

    fireEvent.change(name(), { target: { value: "Fix flaky tests " } });
    fireEvent.change(description(), { target: { value: "Rerun the suite" } });
    expect(screen.getByRole("status")).toHaveTextContent(
      "You already have a workflow with this name.",
    );
    expect(name()).toHaveAttribute("aria-invalid", "true");
    expect(next()).toBeDisabled();
    fireEvent.keyDown(description(), { key: "Enter", metaKey: true });
    expect(onCreate).not.toHaveBeenCalled();

    fireEvent.change(name(), { target: { value: "Fix flaky tests nightly" } });
    expect(screen.queryByRole("status")).toBeNull();
    expect(next()).toBeEnabled();
  });

  it("starts empty each time it opens", () => {
    const { rerender, onOpenChange, onCreate } = renderDialog();
    fireEvent.change(name(), { target: { value: "Fix flaky tests" } });

    rerender(<NewWorkflowDialog open={false} onOpenChange={onOpenChange} onCreate={onCreate} />);
    rerender(<NewWorkflowDialog open onOpenChange={onOpenChange} onCreate={onCreate} />);

    expect(name()).toHaveValue("");
    expect(description()).toHaveValue("");
  });

  it("keeps a long pasted prompt and blocks Create until it fits", async () => {
    const user = userEvent.setup();
    const { onCreate } = renderDialog();
    const masterPrompt = "Plan each agent's work, then report what changed.\n"
      .repeat(60)
      .slice(0, 2647);
    fireEvent.change(name(), { target: { value: "Release readiness" } });

    await user.click(description());
    await user.paste(masterPrompt);

    expect(description()).toHaveValue(masterPrompt);
    expect(description()).toHaveAttribute("aria-invalid", "true");
    expect(descriptionCount()).toHaveTextContent(
      "2,647 / 2,000 characters · Shorten it to create the draft.",
    );
    expect(next()).toBeDisabled();
    fireEvent.keyDown(description(), { key: "Enter", metaKey: true });
    expect(onCreate).not.toHaveBeenCalled();
  });

  it("counts the description's characters as the server does", () => {
    const { onCreate } = renderDialog();
    fireEvent.change(name(), { target: { value: "Release readiness" } });

    // 2,000 code points (4,000 UTF-16 units); surrounding whitespace is not counted.
    const fits = "😀".repeat(2000);
    fireEvent.change(description(), { target: { value: `  ${fits}\n\n` } });
    expect(descriptionCount()).toHaveTextContent("2,000 / 2,000 characters");
    expect(description()).not.toHaveAttribute("aria-invalid");
    fireEvent.click(next());
    expect(onCreate).toHaveBeenCalledWith({ name: "Release readiness", description: fits });
  });

  it("keeps the user's text when saving the draft fails", async () => {
    const onCreate = vi
      .fn()
      .mockRejectedValueOnce(new Error("Name already exists"))
      .mockResolvedValueOnce(undefined);
    const { onOpenChange } = renderDialog({ onCreate });
    fireEvent.change(name(), { target: { value: "Release" } });
    fireEvent.change(description(), { target: { value: "Prepare a release" } });
    fireEvent.click(next());
    expect(await screen.findByRole("alert")).toHaveTextContent("Name already exists");
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(name()).toHaveValue("Release");
    expect(description()).toHaveValue("Prepare a release");
    fireEvent.click(next());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });
});
