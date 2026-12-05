import { createRef, type FormEvent } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FactoryTicketDescription, FactoryTicketTitle } from "./FactoryTicketInlineEditor";

// Markdown rendering and authorized file links retain their existing component coverage.
vi.mock("./FactoryTicketMarkdown", () => ({
  TicketMarkdown: ({ children, sessionId }: { children: string; sessionId?: string | null }) => (
    <div data-testid="markdown" data-session={sessionId}>
      {children}
    </div>
  ),
}));

afterEach(cleanup);

function props() {
  return {
    canEdit: true,
    editing: false,
    busy: false,
    title: "Resolve the redirect",
    formId: "ticket-edit",
    onStart: vi.fn(),
    onCancel: vi.fn(),
    onChange: vi.fn(),
  };
}

function descriptionProps() {
  return {
    ...props(),
    description: "After **sign-in**.",
    value: "Draft description",
    saving: false,
    onSave: vi.fn((event: FormEvent) => event.preventDefault()),
  };
}

describe("inline ticket edit presentation", () => {
  it("offers a keyboard-accessible title entry and leaves read-only titles as headings", () => {
    const options = { ...props(), value: "Draft title" };
    const view = render(<FactoryTicketTitle {...options} />);
    expect(screen.getByRole("heading", { name: options.title })).toBeVisible();
    const entry = screen.getByRole("button", { name: `Edit title: ${options.title}` });
    expect(entry).toHaveTextContent(options.title);
    fireEvent.click(entry);
    expect(options.onStart).toHaveBeenCalledWith("title");
    view.rerender(<FactoryTicketTitle {...options} canEdit={false} editing />);
    expect(screen.getByRole("heading", { name: options.title })).toBeVisible();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("associates the title with the save form and cancels Escape except during composition or saves", () => {
    const options = { ...props(), value: "Draft title", editing: true };
    const view = render(<FactoryTicketTitle {...options} />);
    const input = screen.getByRole("textbox", { name: "Title" });
    expect(input).toHaveAttribute("form", options.formId);
    expect(input).toHaveAttribute("maxlength", "160");
    fireEvent.change(input, { target: { value: "New title" } });
    expect(options.onChange).toHaveBeenCalledWith("New title");
    fireEvent.keyDown(input, { key: "Escape", isComposing: true });
    expect(options.onCancel).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(options.onCancel).toHaveBeenCalledTimes(1);
    view.rerender(<FactoryTicketTitle {...options} busy />);
    fireEvent.keyDown(input, { key: "Escape" });
    expect(options.onCancel).toHaveBeenCalledTimes(1);
  });

  it("routes Add description to description entry and clearly labels an empty read-only view", () => {
    const options = { ...descriptionProps(), description: " \n" };
    const view = render(<FactoryTicketDescription {...options} />);
    fireEvent.click(screen.getByRole("button", { name: "Add description" }));
    expect(options.onStart).toHaveBeenCalledWith("description");
    expect(screen.queryByRole("button", { name: "Edit description" })).toBeNull();
    view.rerender(<FactoryTicketDescription {...options} canEdit={false} />);
    expect(screen.getByText("No description")).toBeVisible();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("uses existing Markdown and file-link rendering without wrapping interactive content in an edit button", () => {
    const options = descriptionProps();
    render(<FactoryTicketDescription {...options} sessionId="readable-session" />);
    expect(screen.getByTestId("markdown")).toHaveTextContent(options.description);
    expect(screen.getByTestId("markdown")).toHaveAttribute("data-session", "readable-session");
    expect(screen.getByTestId("markdown").closest("button")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    expect(options.onStart).toHaveBeenCalledWith("description");
  });

  it("keeps controlled input and errors visible, disables invalid or pending saves, and exposes cancel", () => {
    const options = { ...descriptionProps(), editing: true };
    const view = render(<FactoryTicketDescription {...options} title=" " />);
    const input = screen.getByRole("textbox", { name: "Description" });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(input).toHaveAttribute("maxlength", "3000");
    fireEvent.change(input, { target: { value: "Keep this text" } });
    expect(options.onChange).toHaveBeenCalledWith("Keep this text");
    view.rerender(<FactoryTicketDescription {...options} value="Keep this text" />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(options.onSave).toHaveBeenCalledTimes(1);
    view.rerender(<FactoryTicketDescription {...options} value="Keep this text" busy saving />);
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(input).toBeDisabled();
    view.rerender(
      <FactoryTicketDescription {...options} value="Keep this text" error="Save refused" />,
    );
    expect(input).toHaveValue("Keep this text");
    const error = screen.getByRole("alert");
    expect(error).toHaveTextContent("Save refused");
    expect(input.getAttribute("aria-describedby")?.split(" ")).toContain(error.id);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(options.onCancel).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(input, { key: "Escape" });
    expect(options.onCancel).toHaveBeenCalledTimes(2);
  });

  it("leaves focus to explicit parent requests across rerenders and editor remounts", () => {
    const options = { ...descriptionProps(), editing: true };
    const inputRef = createRef<HTMLTextAreaElement>();
    const view = render(
      <>
        <button type="button">Tools</button>
        <FactoryTicketDescription {...options} inputRef={inputRef} />
      </>,
    );
    const tools = screen.getByRole("button", { name: "Tools" });
    tools.focus();
    view.rerender(
      <>
        <button type="button">Tools</button>
        <FactoryTicketDescription {...options} inputRef={inputRef} busy saving />
      </>,
    );
    expect(tools).toHaveFocus();
    view.rerender(
      <>
        <button type="button">Tools</button>
        <FactoryTicketDescription key="remounted" {...options} inputRef={inputRef} />
      </>,
    );
    expect(tools).toHaveFocus();
    expect(inputRef.current).toHaveValue(options.value);
    inputRef.current?.focus();
    expect(inputRef.current).toHaveFocus();
  });
});
