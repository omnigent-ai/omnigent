import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FactoryTicketLayout } from "./FactoryTicketLayout";

const viewport = vi.hoisted(() => ({ phone: false }));
vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => viewport.phone,
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  viewport.phone = false;
});

function Draft({ label = "Draft" }: { label?: string }) {
  const [draft, setDraft] = useState("");
  return (
    <textarea aria-label={label} value={draft} onChange={(event) => setDraft(event.target.value)} />
  );
}

describe("Factory ticket layout", () => {
  it("keeps title and composer inputs, focus and scroll through phone and expanded presentations", () => {
    const layout = (expanded: boolean) => (
      <MemoryRouter>
        <FactoryTicketLayout
          title="A ticket"
          titleContent={<Draft label="Title" />}
          boardHref="?filter=open"
          expanded={expanded}
          onExpandedChange={vi.fn()}
          onClose={vi.fn()}
          actions={<button type="button">Copy link to ticket</button>}
        >
          {() => <Draft />}
        </FactoryTicketLayout>
      </MemoryRouter>
    );
    const view = render(layout(false));
    const title = screen.getByRole("textbox", { name: "Title" });
    const draft = screen.getByRole("textbox", { name: "Draft" });
    const main = screen.getByTestId("factory-ticket-main");
    fireEvent.change(title, { target: { value: "Unsaved title" } });
    fireEvent.change(draft, { target: { value: "Unsent comment" } });
    main.scrollTop = 180;
    draft.focus();
    viewport.phone = true;
    view.rerender(layout(false));
    expect(screen.getByRole("link", { name: "Back to board" })).toHaveAttribute(
      "href",
      "/?filter=open",
    );
    expect(screen.getByRole("button", { name: "Copy link to ticket" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Expand ticket" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Close ticket" })).toBeNull();
    expect(draft).toHaveFocus();
    viewport.phone = false;
    view.rerender(layout(true));
    view.rerender(layout(false));
    expect(screen.getByRole("textbox", { name: "Title" })).toBe(title);
    expect(title).toHaveValue("Unsaved title");
    expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
    expect(draft).toHaveValue("Unsent comment");
    expect(draft).toHaveFocus();
    expect(main.scrollTop).toBe(180);
  });

  it("moves focus out of a header control hidden by a phone resize", () => {
    const layout = () => (
      <MemoryRouter>
        <FactoryTicketLayout
          title="Ticket"
          boardHref="?"
          expanded={false}
          onExpandedChange={vi.fn()}
          onClose={vi.fn()}
        >
          {() => <p>Details</p>}
        </FactoryTicketLayout>
      </MemoryRouter>
    );
    const view = render(layout());
    screen.getByRole("button", { name: "Expand ticket" }).focus();
    viewport.phone = true;
    view.rerender(layout());
    expect(screen.getByTestId("factory-ticket-panel")).toHaveFocus();
  });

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
