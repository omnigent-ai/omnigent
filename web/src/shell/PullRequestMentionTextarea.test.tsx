// The PR comment editor's `@` menu against the real reviewer-candidates hook, with
// fetch stubbed: participants come first, keys choose, and Escape dismisses.

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { PullRequestCommentComposer } from "./PullRequestCommentComposer";

const PR_URL = "https://github.com/acme/app/pull/7";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function stubCandidates() {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const { pathname } = new URL(String(input), "http://localhost");
    if (!pathname.endsWith("/github/reviewers")) return new Response("{}", { status: 404 });
    return new Response(
      JSON.stringify({
        object: "list",
        data: [
          { login: "octavia", kind: "user", name: "Octavia Butler" },
          { login: "zed", kind: "user", name: null },
          { login: "ops", kind: "team", name: "Operations" },
        ],
        has_more: false,
      }),
      { headers: { "Content-Type": "application/json" } },
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function mount(collaborators: boolean) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PullRequestCommentComposer
        conversationId="conv_1"
        prUrl={PR_URL}
        account="octocat"
        mentions={{
          conversationId: "conv_1",
          prUrl: PR_URL,
          participants: ["octocat-author"],
          collaborators,
        }}
      />
    </QueryClientProvider>,
  );
  return screen.getByRole("textbox", { name: "New PR comment" }) as HTMLTextAreaElement;
}

function type(textbox: HTMLTextAreaElement, value: string) {
  textbox.focus();
  fireEvent.change(textbox, { target: { value, selectionStart: value.length } });
}

it("offers participants, then collaborators and teams, and inserts the chosen handle", async () => {
  const fetchMock = stubCandidates();
  const textbox = mount(true);
  type(textbox, "Thanks");
  expect(fetchMock).not.toHaveBeenCalled();

  type(textbox, "Thanks @o");
  const menu = await screen.findByRole("listbox", { name: "People to mention" });
  await waitFor(() =>
    expect(
      within(menu)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["octocat-author", "octaviaOctavia Butler", "acme/opsOperations"]),
  );
  expect(within(menu).getAllByRole("option")[0]).toHaveAttribute("aria-selected", "true");

  fireEvent.keyDown(textbox, { key: "ArrowDown" });
  expect(textbox).toHaveAttribute(
    "aria-activedescendant",
    within(menu).getAllByRole("option")[1].id,
  );
  fireEvent.keyDown(textbox, { key: "Enter" });
  await waitFor(() => expect(textbox).toHaveValue("Thanks @octavia "));
  expect(textbox.selectionStart).toBe("Thanks @octavia ".length);
  expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  expect(fetchMock).toHaveBeenCalledTimes(1);

  type(textbox, "Thanks @octavia and @");
  await screen.findByRole("listbox", { name: "People to mention" });
  fireEvent.keyDown(textbox, { key: "Escape" });
  expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  type(textbox, "Thanks @octavia and @z");
  expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  type(textbox, "Thanks @octavia and @z, @z");
  fireEvent.click(await screen.findByRole("option", { name: "zed" }));
  await waitFor(() => expect(textbox).toHaveValue("Thanks @octavia and @z, @zed "));
});

it("offers only participants when the provider cannot list collaborators", async () => {
  const fetchMock = stubCandidates();
  const textbox = mount(false);
  type(textbox, "@");
  expect(await screen.findByRole("option", { name: "octocat-author" })).toBeVisible();
  type(textbox, "@zz");
  expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});
