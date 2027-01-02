import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type * as ConversationsModule from "@/hooks/useConversations";
import type { Conversation, SessionTitleSuggestion } from "@/hooks/useConversations";

import { RenameSessionDialog } from "./RenameSessionDialog";

const rename = vi.hoisted(() => vi.fn());
const suggest = vi.hoisted(() => vi.fn());
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useRenameConversation: () => ({ mutate: rename, isPending: false }),
  suggestSessionTitle: suggest,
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
  suggest.mockReset();
});

function renderDialog(conversation: Conversation = SESSION, autoSuggest = false) {
  const onOpenChange = vi.fn();
  const view = render(
    <RenameSessionDialog
      conversation={conversation}
      open
      onOpenChange={onOpenChange}
      autoSuggest={autoSuggest}
    />,
  );
  const rerender = (next: Conversation) =>
    view.rerender(
      <RenameSessionDialog
        conversation={next}
        open
        onOpenChange={onOpenChange}
        autoSuggest={autoSuggest}
      />,
    );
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

describe("RenameSessionDialog title suggestions", () => {
  it("asks for a suggestion as the dialog opens and shows it in the field", async () => {
    suggest.mockResolvedValue({ title: "Parser rewrite planning", reason: null });
    const { field } = renderDialog(SESSION, true);
    await waitFor(() => expect(suggest).toHaveBeenCalledWith("c1", expect.any(AbortSignal)));
    await waitFor(() => expect(field).toHaveValue("Parser rewrite planning"));
    // A suggestion is only proposed; nothing is saved without confirmation.
    expect(rename).not.toHaveBeenCalled();
  });

  it("holds the field empty and disabled while a suggestion is generating", async () => {
    let resolve!: (value: SessionTitleSuggestion) => void;
    suggest.mockReturnValue(
      new Promise<SessionTitleSuggestion>((r) => {
        resolve = r;
      }),
    );
    const { field } = renderDialog(SESSION, true);
    await waitFor(() => expect(field).toBeDisabled());
    // Empty rather than pre-filled, so the suggestion cannot land on typed text.
    expect(field).toHaveValue("");
    expect(screen.getByTestId("suggest-session-title")).toBeDisabled();

    await act(async () => resolve({ title: "Parser rewrite", reason: null }));
    await waitFor(() => expect(field).not.toBeDisabled());
    expect(field).toHaveValue("Parser rewrite");
  });

  it("saves only when the user confirms the suggestion", async () => {
    suggest.mockResolvedValue({ title: "Parser rewrite planning", reason: null });
    const { field, onOpenChange } = renderDialog(SESSION, true);
    await waitFor(() => expect(field).toHaveValue("Parser rewrite planning"));
    expect(rename).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Rename" }));
    expect(rename).toHaveBeenCalledExactlyOnceWith({ id: "c1", title: "Parser rewrite planning" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("leaves the title alone and explains why when a suggestion is unavailable", async () => {
    suggest.mockResolvedValue({ title: null, reason: "inactive" });
    const { field } = renderDialog(SESSION, true);
    await waitFor(() =>
      expect(screen.getByTestId("suggest-session-title-error")).toHaveTextContent(
        "Suggestions aren't available while this session is stopped.",
      ),
    );
    expect(field).toHaveValue("Backlog TL");
  });

  it("keeps the title when the suggestion request fails", async () => {
    suggest.mockRejectedValue(new Error("network is down"));
    const { field } = renderDialog(SESSION, true);
    await waitFor(() =>
      expect(screen.getByTestId("suggest-session-title-error")).toHaveTextContent(
        "Couldn't suggest a title for this session.",
      ),
    );
    expect(field).toHaveValue("Backlog TL");
  });

  it("offers Regenerate after a suggestion and asks again", async () => {
    suggest.mockResolvedValue({ title: "Parser rewrite planning", reason: null });
    const { field } = renderDialog(SESSION, true);
    await waitFor(() => expect(field).toHaveValue("Parser rewrite planning"));

    const button = screen.getByTestId("suggest-session-title");
    expect(button).toHaveTextContent("Regenerate");
    suggest.mockResolvedValue({ title: "Rewriting the parser", reason: null });
    await userEvent.click(button);
    await waitFor(() => expect(field).toHaveValue("Rewriting the parser"));
    expect(suggest).toHaveBeenCalledTimes(2);
  });

  it("suggests on demand from the button when the dialog did not ask on open", async () => {
    suggest.mockResolvedValue({ title: "Parser rewrite planning", reason: null });
    const { field } = renderDialog(SESSION);
    expect(suggest).not.toHaveBeenCalled();
    expect(field).toHaveValue("Backlog TL");

    await userEvent.click(screen.getByTestId("suggest-session-title"));
    await waitFor(() => expect(field).toHaveValue("Parser rewrite planning"));
  });

  it("does not retrigger the opening suggestion when a new title arrives", async () => {
    suggest.mockResolvedValue({ title: "Parser rewrite planning", reason: null });
    const { rerender } = renderDialog(SESSION, true);
    await waitFor(() => expect(suggest).toHaveBeenCalledTimes(1));

    rerender({ ...SESSION, title: "Renamed elsewhere", updated_at: 200 });
    expect(suggest).toHaveBeenCalledTimes(1);
  });
});
