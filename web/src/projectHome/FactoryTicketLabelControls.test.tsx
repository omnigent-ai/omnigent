import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { TICKET_LABELS_MAX, type TicketEdit, type TicketLabel } from "@/lib/factoryApi";
import {
  ExplicitApprovalLabelContext,
  TicketLabelChips,
  TicketLabelEditor,
} from "./FactoryTicketLabelControls";

function setup(labels: TicketLabel[], save = vi.fn(async (_edit: TicketEdit) => {})) {
  function Editor() {
    const write = useMutation({ mutationFn: save, retry: false });
    return <TicketLabelEditor labels={labels} write={write} />;
  }
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <Editor />
    </QueryClientProvider>,
  );
  return { user: userEvent.setup(), save };
}

afterEach(cleanup);

it("enforces the label cap in the new form while allowing replacement", async () => {
  const labels = Array.from({ length: TICKET_LABELS_MAX }, (_, index) => ({
    key: `label-${index}`,
    value: "old",
  }));
  const { user, save } = setup(labels);
  await user.click(screen.getByRole("button", { name: "Add or remove labels" }));
  const key = screen.getByRole("textbox", { name: "Key" });
  expect(key).toHaveFocus();
  await user.type(key, "extra{Enter}");
  expect(screen.getByRole("alert")).toHaveTextContent("A ticket holds at most 20 labels");
  expect(save).not.toHaveBeenCalled();
  await user.clear(key);
  await user.type(key, "label-0");
  expect(screen.getByText("Replaces label-0: old")).toBeInTheDocument();
  await user.type(screen.getByRole("textbox", { name: "Value" }), "new");
  await user.keyboard("{Enter}");
  await waitFor(() =>
    expect(save).toHaveBeenCalledWith(
      { add_labels: [{ key: "label-0", value: "new" }] },
      expect.anything(),
    ),
  );
});

it.each([
  { key: "x".repeat(65), value: "", error: "Label names can be at most 64 characters" },
  { key: "context", value: "x".repeat(257), error: "Label values can be at most 256 characters" },
])("validates the separate fields: $error", async ({ key, value, error }) => {
  const { user, save } = setup([]);
  await user.click(screen.getByRole("button", { name: "Add or remove labels" }));
  await user.type(screen.getByRole("textbox", { name: "Key" }), key);
  if (value) await user.type(screen.getByRole("textbox", { name: "Value" }), value);
  await user.click(screen.getByRole("button", { name: "Add" }));
  expect(screen.getByRole("alert")).toHaveTextContent(error);
  expect(save).not.toHaveBeenCalled();
});

it.each(["risk-ok", "needs-human"])(
  "keeps the form and server refusal when %s is forbidden",
  async (key) => {
    const reason = `You cannot set ${key}`;
    const save = vi.fn(async (_edit: TicketEdit) => {
      throw new Error(reason);
    });
    const { user } = setup([], save);
    await user.click(screen.getByRole("button", { name: "Add or remove labels" }));
    await user.type(screen.getByRole("textbox", { name: "Key" }), `${key}{Enter}`);
    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(screen.getByRole("textbox", { name: "Key" })).toHaveValue(key);
    expect(screen.queryByRole("option", { name: key })).toBeNull();
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Add or remove labels" }));
    await user.type(screen.getByRole("textbox", { name: "Key" }), "   ");
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  },
);

it("renders a forged historic approval label as ordinary metadata under explicit policy", () => {
  render(
    <ExplicitApprovalLabelContext.Provider value={true}>
      <TicketLabelChips
        labels={[{ key: "approved", value: "a".repeat(40) }]}
        ask={null}
        viewerId={null}
      />
    </ExplicitApprovalLabelContext.Provider>,
  );
  expect(screen.queryByTestId("factory-label-approved")).toBeNull();
  expect(screen.getByText("approved: aaaaaaa")).toBeInTheDocument();
  expect(screen.queryByText(/Approved at/)).toBeNull();
});

it.each([false, true])("preserves older-client approved presentation (compact=%s)", (compact) => {
  const { rerender } = render(
    <TicketLabelChips labels={[]} ask={null} viewerId={null} compact={compact} />,
  );
  expect(screen.queryByText(/Approved at/)).toBeNull();
  rerender(
    <TicketLabelChips
      labels={[{ key: "approved", value: "b".repeat(40) }]}
      ask={null}
      viewerId={null}
      compact={compact}
    />,
  );
  expect(screen.getByText("Approved at bbbbbbb")).toBeInTheDocument();
});
