import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WorkflowStepDialog, type WorkflowStepDialogProps } from "./WorkflowStepDialog";

// Covers the step dialog's edit and comment tabs: saving, discarding and the disabled reasons.

const STEP = { id: "fix", name: "Fix the test", goal: "The suite passes", depends_on: ["explore"] };

function renderDialog(props: Partial<WorkflowStepDialogProps> = {}) {
  const handlers = {
    onClose: vi.fn(),
    onSave: vi.fn(async () => undefined),
    onComment: vi.fn(),
  };
  render(<WorkflowStepDialog step={STEP} number={2} total={3} {...handlers} {...props} />);
  return handlers;
}

const name = () => screen.getByTestId("workflow-step-name");
const goal = () => screen.getByTestId("workflow-step-goal");
const save = () => screen.getByTestId("workflow-step-save");

describe("WorkflowStepDialog", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("saves the step's trimmed name, with an emptied description as none", async () => {
    const { onSave, onClose } = renderDialog();
    expect(screen.getByRole("dialog", { name: "Fix the test" })).toHaveTextContent("Step 2 of 3");
    expect(name()).toHaveValue("Fix the test");
    expect(goal()).toHaveValue("The suite passes");
    expect(save()).toBeDisabled();

    fireEvent.change(name(), { target: { value: "   " } });
    expect(save()).toBeDisabled();
    fireEvent.change(name(), { target: { value: " Fix the flaky test " } });
    fireEvent.change(goal(), { target: { value: "  " } });
    fireEvent.keyDown(goal(), { key: "Enter", ctrlKey: true });

    expect(onSave).toHaveBeenCalledExactlyOnceWith({ name: "Fix the flaky test", goal: null });
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
  });

  it("sends a trimmed comment from Cmd+Enter", () => {
    const { onComment, onClose, onSave } = renderDialog();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Comment" }));
    const comment = screen.getByTestId("workflow-step-comment");
    fireEvent.keyDown(comment, { key: "Enter", metaKey: true });
    expect(onComment).not.toHaveBeenCalled();

    fireEvent.change(comment, { target: { value: " Rerun it three times first " } });
    fireEvent.keyDown(comment, { key: "Enter", metaKey: true });
    expect(onComment).toHaveBeenCalledExactlyOnceWith("Rerun it three times first");
    expect(onClose).toHaveBeenCalledOnce();
    expect(onSave).not.toHaveBeenCalled();
  });

  it("asks before discarding an unsaved edit", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    // A stored name with stray spaces isn't an edit.
    const { onClose } = renderDialog({ step: { ...STEP, name: " Fix the test " } });
    expect(save()).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(confirm).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledOnce();

    fireEvent.change(name(), { target: { value: "Fix it" } });
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    expect(confirm).toHaveBeenCalledOnce();
    expect(onClose).toHaveBeenCalledOnce();
    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("asks before a sent comment drops an unsaved edit", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { onComment, onClose } = renderDialog();
    fireEvent.change(name(), { target: { value: "Fix it" } });
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Comment" }));
    const comment = screen.getByTestId("workflow-step-comment");
    fireEvent.change(comment, { target: { value: "Rerun it first" } });
    fireEvent.click(screen.getByTestId("workflow-step-send-comment"));
    expect(confirm).toHaveBeenCalledOnce();
    expect(onComment).not.toHaveBeenCalled();

    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByTestId("workflow-step-send-comment"));
    expect(onComment).toHaveBeenCalledExactlyOnceWith("Rerun it first");
    expect(onClose).toHaveBeenCalledOnce();
  });
});
