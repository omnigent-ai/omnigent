import { useState } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FactoryTicketPullRequestInput } from "./FactoryTicketPullRequestInput";

afterEach(cleanup);

function Draft({ disabled = false }: { disabled?: boolean }) {
  const [url, setUrl] = useState("");
  return <FactoryTicketPullRequestInput value={url} onChange={setUrl} disabled={disabled} />;
}

it("opens without submitting the comment, keeps the controlled URL and removes it explicitly", async () => {
  const submit = vi.fn((event: React.FormEvent) => event.preventDefault());
  render(
    <form onSubmit={submit}>
      <Draft />
    </form>,
  );
  const attach = screen.getByRole("button", { name: "Attach PR" });
  fireEvent.click(attach);
  const input = screen.getByRole("textbox", { name: "Pull request URL" });
  await waitFor(() => expect(input).toHaveFocus());
  fireEvent.change(input, { target: { value: "https://github.com/example/repo/pull/7" } });
  fireEvent.click(attach);
  expect(input).toHaveValue("https://github.com/example/repo/pull/7");
  expect(submit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Remove pull request" }));
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  expect(attach).toHaveFocus();
  fireEvent.click(attach);
  expect(screen.getByRole("textbox")).toHaveValue("");
});

it("shows a restored URL and locks both editing and removal while the parent posts", () => {
  const change = vi.fn();
  const props = { value: "invalid link kept for correction", onChange: change };
  const { rerender } = render(<FactoryTicketPullRequestInput {...props} />);
  const input = screen.getByRole("textbox", { name: "Pull request URL" });
  input.focus();
  rerender(<FactoryTicketPullRequestInput {...props} disabled />);
  expect(input).toHaveValue(props.value);
  expect(input).toBeDisabled();
  expect(screen.getByRole("button", { name: "Remove pull request" })).toBeDisabled();
  expect(change).not.toHaveBeenCalled();
});

it("blocks implicit Enter submission while keeping the comment's command shortcut", () => {
  const submit = vi.fn((event: React.FormEvent) => event.preventDefault());
  render(
    <form onSubmit={submit}>
      <FactoryTicketPullRequestInput
        value="https://github.com/example/repo/pull/7"
        onChange={() => undefined}
      />
      <button type="submit">Comment</button>
    </form>,
  );
  const input = screen.getByRole("textbox", { name: "Pull request URL" });
  expect(fireEvent.keyDown(input, { key: "Enter" })).toBe(false);
  expect(submit).not.toHaveBeenCalled();
  fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
  expect(submit).toHaveBeenCalledTimes(1);
});

it.each([{ isComposing: true }, { keyCode: 229 }])(
  "lets IME Enter finish composition without invoking the shortcut: %o",
  (composition) => {
    const submit = vi.fn((event: React.FormEvent) => event.preventDefault());
    render(
      <form onSubmit={submit}>
        <FactoryTicketPullRequestInput value="draft" onChange={() => undefined} />
      </form>,
    );
    expect(
      fireEvent.keyDown(screen.getByRole("textbox"), {
        key: "Enter",
        ctrlKey: true,
        ...composition,
      }),
    ).toBe(true);
    expect(submit).not.toHaveBeenCalled();
  },
);
