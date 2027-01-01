// Guards label validation and distinct explicit-role versus unassigned picker writes.
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import {
  LEAD_IDENTITY_ID,
  TICKET_LABELS_MAX,
  type IdentityPage,
  type TicketEdit,
  type TicketLabel,
} from "@/lib/factoryApi";
import { TicketAssigneePicker, TicketLabelEditor } from "./FactoryTicketLabelControls";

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

it("lists the Lead once and allows clearing and explicitly assigning it", async () => {
  const identities: IdentityPage = {
    data: [
      {
        id: LEAD_IDENTITY_ID,
        name: "Lead",
        is_lead: true,
        instructions: "Coordinate work.",
        session_overrides: {},
        active_session_id: null,
        created_by_session_id: null,
        router: true,
        reviewer: false,
        retired: null,
      },
    ],
    next_cursor: null,
    router_identity_id: LEAD_IDENTITY_ID,
  };
  const save = vi.fn(async (_edit: TicketEdit) => {});
  function Picker({ labels }: { labels: TicketLabel[] }) {
    const write = useMutation({ mutationFn: save, retry: false });
    return (
      <>
        <span id="assignee-label">Assignee</span>
        <TicketAssigneePicker
          labelId="assignee-label"
          labels={labels}
          identities={identities}
          canEdit
          write={write}
        />
      </>
    );
  }
  const client = new QueryClient();
  const tree = (labels: TicketLabel[]) => (
    <QueryClientProvider client={client}>
      <Picker labels={labels} />
    </QueryClientProvider>
  );
  const view = render(
    tree([{ key: "assignee", value: "Lead", identity_id: "00000000000000000000000000000001" }]),
  );
  const user = userEvent.setup();
  const trigger = screen.getByRole("combobox", { name: "Assignee" });
  await user.click(trigger);
  // The Lead is offered once, next to Unassigned.
  expect(screen.getAllByRole("option")).toHaveLength(2);
  expect(screen.getAllByRole("option", { name: /Lead/ })).toHaveLength(1);
  expect(screen.getByRole("option", { name: "Unassigned" })).toBeVisible();
  await user.click(screen.getByRole("option", { name: "Unassigned" }));
  await waitFor(() =>
    expect(save).toHaveBeenLastCalledWith({ remove_labels: ["assignee"] }, expect.anything()),
  );
  view.rerender(tree([]));
  expect(trigger).toHaveTextContent("Unassigned");
  await user.click(trigger);
  await user.click(screen.getByRole("option", { name: "Lead" }));
  await waitFor(() =>
    expect(save).toHaveBeenLastCalledWith(
      { add_labels: [{ key: "assignee", value: LEAD_IDENTITY_ID }] },
      expect.anything(),
    ),
  );
});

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
