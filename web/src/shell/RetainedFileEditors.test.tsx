import { Suspense, startTransition, type ReactNode } from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { RetainedFileEditors } from "./RetainedFileEditors";

const blocked = new Promise<never>(() => {});

function Suspend({ active, children }: { active: boolean; children: ReactNode }) {
  if (active) throw blocked;
  return children;
}

function Editors({ owner, suspended }: { owner: string; suspended: boolean }) {
  return (
    <Suspense fallback={<span>Loading</span>}>
      <RetainedFileEditors owner={owner}>
        {(dirty) => (
          <Suspend active={suspended}>
            <div data-testid={`editor-${owner}`}>
              <button type="button" onClick={() => dirty(true)}>
                Edit
              </button>
            </div>
          </Suspend>
        )}
      </RetainedFileEditors>
    </Suspense>
  );
}

describe("RetainedFileEditors", () => {
  it("keeps the committed owner when a switch suspends and an edit interrupts it", () => {
    const view = render(<Editors owner="a" suspended={false} />);
    const editorA = screen.getByTestId("editor-a");
    act(() => {
      startTransition(() => view.rerender(<Editors owner="b" suspended />));
    });
    fireEvent.click(within(editorA).getByRole("button", { name: "Edit" }));
    expect(screen.getByTestId("editor-a")).toBe(editorA);
    expect(editorA.closest("[hidden]")).toBeNull();
    view.rerender(<Editors owner="b" suspended={false} />);
    expect(editorA.closest("[hidden]")).toHaveAttribute("inert");
    expect(screen.getByTestId("editor-b")).toBeInTheDocument();
  });
});
