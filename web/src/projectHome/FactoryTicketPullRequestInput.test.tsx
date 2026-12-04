import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { FactoryTicketPullRequestInput } from "./FactoryTicketPullRequestInput";

it("keeps the controlled URL and cancels without attaching", () => {
  const attach = vi.fn();
  const cancel = vi.fn();
  function Draft() {
    const [url, setUrl] = useState("");
    return (
      <FactoryTicketPullRequestInput
        id="attach"
        value={url}
        onChange={setUrl}
        onAttach={attach}
        onCancel={cancel}
      />
    );
  }
  render(<Draft />);
  const input = screen.getByRole("textbox", { name: "Pull request URL" });
  expect(screen.getByRole("button", { name: "Attach" })).toBeDisabled();
  fireEvent.change(input, { target: { value: "https://github.com/example/repo/pull/7" } });
  expect(input).toHaveValue("https://github.com/example/repo/pull/7");
  fireEvent.keyDown(input, { key: "Escape" });
  expect(cancel).toHaveBeenCalledTimes(1);
  expect(attach).not.toHaveBeenCalled();
});

it.each([
  ["Enter", {}],
  ["Ctrl+Enter", { ctrlKey: true }],
  ["Cmd+Enter", { metaKey: true }],
])("submits the dedicated attachment form once with %s", (_name, modifiers) => {
  const attach = vi.fn();
  render(
    <FactoryTicketPullRequestInput
      id="attach"
      value=" https://github.com/example/repo/pull/7 "
      onChange={() => undefined}
      onAttach={attach}
      onCancel={() => undefined}
    />,
  );
  expect(fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", ...modifiers })).toBe(
    false,
  );
  expect(attach).toHaveBeenCalledExactlyOnceWith("https://github.com/example/repo/pull/7");
});

it("locks editing, attach and cancel while the request is pending", () => {
  const attach = vi.fn();
  const change = vi.fn();
  const cancel = vi.fn();
  render(
    <FactoryTicketPullRequestInput
      id="attach"
      value="kept URL"
      pending
      onChange={change}
      onAttach={attach}
      onCancel={cancel}
    />,
  );
  expect(screen.getByRole("textbox")).toHaveAttribute("readonly");
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "blocked edit" } });
  expect(change).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Attaching…" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  fireEvent.submit(screen.getByRole("form"));
  fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
  expect(attach).not.toHaveBeenCalled();
  expect(cancel).not.toHaveBeenCalled();
});

it.each([{ isComposing: true }, { keyCode: 229 }])(
  "leaves IME Enter to composition: %o",
  (composition) => {
    const attach = vi.fn();
    render(
      <FactoryTicketPullRequestInput
        id="attach"
        value="draft"
        onChange={() => undefined}
        onAttach={attach}
        onCancel={() => undefined}
      />,
    );
    expect(
      fireEvent.keyDown(screen.getByRole("textbox"), {
        key: "Enter",
        ...composition,
      }),
    ).toBe(true);
    expect(attach).not.toHaveBeenCalled();
  },
);

it("prevents a held Enter from sending a second attachment", () => {
  const attach = vi.fn();
  render(
    <FactoryTicketPullRequestInput
      id="attach"
      value="kept URL"
      onChange={() => undefined}
      onAttach={attach}
      onCancel={() => undefined}
    />,
  );
  expect(fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter", repeat: true })).toBe(
    false,
  );
  expect(attach).not.toHaveBeenCalled();
});
