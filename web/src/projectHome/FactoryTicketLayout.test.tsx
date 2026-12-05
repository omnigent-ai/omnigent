import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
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

function HistoryProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="history-location">{location.pathname + location.search}</output>
      <button type="button" onClick={() => navigate(-1)}>
        Browser Back
      </button>
    </>
  );
}

describe("Factory ticket layout", () => {
  it("replaces the phone ticket history entry when returning to the board", () => {
    viewport.phone = true;
    render(
      <MemoryRouter initialEntries={["/previous", "/board?ticket=current"]} initialIndex={1}>
        <FactoryTicketLayout
          title="Ticket"
          boardHref="/board"
          expanded={false}
          onExpandedChange={vi.fn()}
          onClose={vi.fn()}
        >
          {() => <p>Details</p>}
        </FactoryTicketLayout>
        <HistoryProbe />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("link", { name: "Back to board" }));
    expect(screen.getByTestId("history-location")).toHaveTextContent("/board");
    fireEvent.click(screen.getByRole("button", { name: "Browser Back" }));
    expect(screen.getByTestId("history-location")).toHaveTextContent("/previous");
  });

  it("restores the reading position on reopen without carrying it to another ticket", () => {
    const layout = (scrollKey: string) => (
      <MemoryRouter>
        <FactoryTicketLayout
          title="Ticket"
          scrollKey={scrollKey}
          boardHref="?"
          expanded={false}
          onExpandedChange={vi.fn()}
          onClose={vi.fn()}
        >
          {() => <p>Ticket content</p>}
        </FactoryTicketLayout>
      </MemoryRouter>
    );
    const view = render(layout("ticket-reading-first"));
    const main = screen.getByTestId("factory-ticket-main");
    main.scrollTop = 240;
    fireEvent.scroll(main);
    view.unmount();
    const reopened = render(layout("ticket-reading-first"));
    expect(screen.getByTestId("factory-ticket-main").scrollTop).toBe(240);
    reopened.rerender(layout("ticket-reading-second"));
    expect(screen.getByTestId("factory-ticket-main").scrollTop).toBe(0);
  });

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
    const submit = vi.fn();
    function Properties() {
      const [editing, setEditing] = useState(false);
      return (
        <>
          <p>Stage: Open</p>
          <button type="button" onClick={() => setEditing(true)}>
            Attach PR
          </button>
          {editing && (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                submit();
              }}
            >
              <input aria-label="Pull request URL" />
              <button type="submit">Attach</button>
            </form>
          )}
        </>
      );
    }
    const properties = <Properties />;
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
          {() => (
            <>
              <h3>Details</h3>
              <Draft />
            </>
          )}
        </FactoryTicketLayout>
      </MemoryRouter>
    );
    const view = render(layout(false));
    const draft = screen.getByRole("textbox", { name: "Draft" });
    fireEvent.change(draft, { target: { value: "Keep this unsaved text" } });
    fireEvent.click(screen.getByRole("button", { name: "Attach PR" }));
    const input = screen.getByRole("textbox", { name: "Pull request URL" }) as HTMLInputElement;
    input.focus();
    expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();

    width = 900;
    view.rerender(layout(true));
    const propertiesColumn = screen.getByRole("complementary", { name: "Ticket properties" });
    expect(within(propertiesColumn).getByText("Stage: Open")).toBeInTheDocument();
    expect(propertiesColumn).toHaveClass("overflow-y-auto");
    expect(propertiesColumn.className).not.toMatch(/\bborder-/);
    expect(
      within(screen.getByTestId("factory-ticket-content")).queryByText("Stage: Open"),
    ).toBeNull();
    expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
    expect(draft).toHaveValue("Keep this unsaved text");
    expect(screen.getByRole("textbox", { name: "Pull request URL" })).toBe(input);
    expect(input).toHaveValue("");
    expect(input).toHaveFocus();
    fireEvent.change(input, { target: { value: "https://example.com/pull/7" } });
    input.setSelectionRange(8, 15);

    viewport.phone = true;
    view.rerender(layout(true));
    expect(screen.getByRole("textbox", { name: "Pull request URL" })).toBe(input);
    expect(input).toHaveFocus();
    expect(input.selectionStart).toBe(8);
    expect(input.selectionEnd).toBe(15);
    viewport.phone = false;

    width = 899;
    view.rerender(layout(true));
    expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();
    expect(
      within(screen.getByTestId("factory-ticket-main")).getByText("Stage: Open"),
    ).toBeInTheDocument();
    view.rerender(layout(false));
    expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
    expect(draft).toHaveValue("Keep this unsaved text");
    expect(screen.getByRole("textbox", { name: "Pull request URL" })).toBe(input);
    expect(input).toHaveValue("https://example.com/pull/7");
    expect(input).toHaveFocus();
    expect(input.selectionStart).toBe(8);
    expect(input.selectionEnd).toBe(15);
    expect(submit).not.toHaveBeenCalled();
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
