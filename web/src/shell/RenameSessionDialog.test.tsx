import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type * as ConversationsModule from "@/hooks/useConversations";
import type { Conversation } from "@/hooks/useConversations";

import { RenameSessionDialog } from "./RenameSessionDialog";

const rename = vi.hoisted(() => vi.fn());
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useRenameConversation: () => ({ mutate: rename, isPending: false }),
}));

const SESSION: Conversation = {
  id: "c1",
  object: "conversation",
  title: "Backlog TL",
  created_at: 0,
  updated_at: 100,
  labels: {},
  permission_level: null,
  owner: "viewer",
};

afterEach(() => {
  cleanup();
  rename.mockReset();
});

function renderDialog(conversation: Conversation = SESSION) {
  const onOpenChange = vi.fn();
  const view = render(
    <RenameSessionDialog conversation={conversation} open onOpenChange={onOpenChange} />,
  );
  const rerender = (next: Conversation) =>
    view.rerender(<RenameSessionDialog conversation={next} open onOpenChange={onOpenChange} />);
  return {
    field: screen.getByRole<HTMLInputElement>("textbox", { name: "Session name" }),
    onOpenChange,
    rerender,
  };
}

function expectWholeNameSelected(field: HTMLInputElement) {
  expect(field).toHaveFocus();
  expect([field.selectionStart, field.selectionEnd]).toEqual([0, field.value.length]);
}

describe("RenameSessionDialog", () => {
  it("opens with the whole name selected, so typing replaces it", async () => {
    const { field } = renderDialog();
    await waitFor(() => expectWholeNameSelected(field));
    await userEvent.keyboard("Parser rewrite");
    expect(field).toHaveValue("Parser rewrite");
  });

  it("appends after → moves the caret to the end of the selected name", async () => {
    const { field } = renderDialog();
    await waitFor(() => expectWholeNameSelected(field));
    await userEvent.keyboard("{ArrowRight} 2");
    expect(field).toHaveValue("Backlog TL 2");
  });

  it("keeps the name selected through re-renders, a new title from the server included", async () => {
    const { field, rerender } = renderDialog();
    await waitFor(() => expectWholeNameSelected(field));
    rerender({ ...SESSION });
    rerender({ ...SESSION, title: "Renamed elsewhere", updated_at: 200 });
    expect(field).toHaveValue("Backlog TL");
    expectWholeNameSelected(field);
  });

  it("gets the selection back when focus wanders out of the dialog and returns", async () => {
    const outside = document.createElement("button");
    document.body.append(outside);
    const { field } = renderDialog();
    await waitFor(() => expectWholeNameSelected(field));
    act(() => outside.focus());
    act(() => field.focus());
    expectWholeNameSelected(field);
    outside.remove();
  });

  it("closes on Escape without renaming", async () => {
    const { field, onOpenChange } = renderDialog();
    await waitFor(() => expectWholeNameSelected(field));
    fireEvent.keyDown(field, { key: "Escape" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(rename).not.toHaveBeenCalled();
  });

  it("renames to what was typed over the selection on Enter", async () => {
    const { field, onOpenChange } = renderDialog();
    await waitFor(() => expectWholeNameSelected(field));
    await userEvent.keyboard("  Parser rewrite {Enter}");
    expect(rename).toHaveBeenCalledExactlyOnceWith({ id: "c1", title: "Parser rewrite" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});
