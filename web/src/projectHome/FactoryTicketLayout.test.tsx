import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FactoryTicketLayout } from "./FactoryTicketLayout";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function Draft() {
  const [draft, setDraft] = useState("");
  return (
    <textarea aria-label="Draft" value={draft} onChange={(event) => setDraft(event.target.value)} />
  );
}

describe("Factory ticket layout", () => {
  it("uses the expanded panel's 900 px boundary and keeps the main draft mounted", () => {
    let width = 1000;
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => width);
    const properties = <p>Stage: Open</p>;
    const layout = (expanded: boolean) => (
      <MemoryRouter>
        <FactoryTicketLayout
          title="Review the change"
          boardHref="?filter=open"
          expanded={expanded}
          onExpandedChange={vi.fn()}
          onClose={vi.fn()}
          properties={properties}
        >
          {(twoColumns) => (
            <>
              <h3>Details</h3>
              {!twoColumns && properties}
              <Draft />
            </>
          )}
        </FactoryTicketLayout>
      </MemoryRouter>
    );
    const view = render(layout(false));
    const draft = screen.getByRole("textbox", { name: "Draft" });
    fireEvent.change(draft, { target: { value: "Keep this unsaved text" } });
    expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();

    width = 900;
    view.rerender(layout(true));
    const propertiesColumn = screen.getByRole("complementary", { name: "Ticket properties" });
    expect(within(propertiesColumn).getByText("Stage: Open")).toBeInTheDocument();
    expect(propertiesColumn).toHaveClass("overflow-y-auto");
    expect(propertiesColumn.className).not.toMatch(/\bborder-/);
    expect(within(screen.getByTestId("factory-ticket-main")).queryByText("Stage: Open")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
    expect(draft).toHaveValue("Keep this unsaved text");

    width = 899;
    view.rerender(layout(true));
    expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();
    expect(
      within(screen.getByTestId("factory-ticket-main")).getByText("Stage: Open"),
    ).toBeInTheDocument();
    view.rerender(layout(false));
    expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
    expect(draft).toHaveValue("Keep this unsaved text");
  });

  it("bounds the expanded title, links back to the board, and exposes restore and close", () => {
    const onExpandedChange = vi.fn();
    const onClose = vi.fn();
    const title = "Review the change with a title that can exceed the available header width";
    render(
      <MemoryRouter>
        <FactoryTicketLayout
          title={title}
          boardHref="?filter=open"
          expanded
          onExpandedChange={onExpandedChange}
          onClose={onClose}
        >
          {() => <p>Details</p>}
        </FactoryTicketLayout>
      </MemoryRouter>,
    );
    expect(screen.getByRole("heading", { name: title })).toHaveAttribute("title", title);
    expect(screen.getByRole("heading", { name: title })).toHaveClass("truncate", "min-w-0");
    expect(screen.getByRole("link", { name: "Board" })).toHaveAttribute("href", "/?filter=open");
    fireEvent.click(screen.getByRole("button", { name: "Restore ticket panel" }));
    expect(onExpandedChange).toHaveBeenCalledWith(false);
    fireEvent.click(screen.getByRole("button", { name: "Close ticket" }));
    expect(onClose).toHaveBeenCalledOnce();
  });
});
