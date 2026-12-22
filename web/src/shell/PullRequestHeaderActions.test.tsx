// A pull request's own header actions: a Refresh pull request button, then the Pull request
// actions menu with its links and its removals, each run as its shared command says, with a
// failed refresh said under it.

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import {
  AVAILABLE,
  type CommandAvailability,
  HIDDEN,
  isCommandListed,
  unavailableBecause,
} from "@/store/paletteCommands";

import {
  pullRequestCommands,
  REFRESH_BLOCKED_REASON,
  REFRESHING_PULL_REQUEST_REASON,
} from "./pullRequestCommands/model";
import { PullRequestHeaderActions, PullRequestRefreshNotice } from "./PullRequestHeaderActions";

const TARGET = { url: "https://github.com/acme/app/pull/7", number: 7, title: "Fix it" };
type Facts = Parameters<typeof pullRequestCommands>[1];

function renderActions({
  refresh = AVAILABLE,
  refreshing = false,
  removal = "available",
  finished = AVAILABLE,
}: {
  refresh?: Facts["refresh"];
  refreshing?: boolean;
  removal?: Facts["removal"];
  finished?: CommandAvailability;
} = {}) {
  const runs = new Map<string, ReturnType<typeof vi.fn>>();
  const commands = pullRequestCommands(TARGET, {
    openable: false,
    reviewSite: null,
    removal,
    refresh,
  })
    .filter((command) => isCommandListed(command.availability))
    .map((command) => {
      const run = vi.fn();
      runs.set(command.id, run);
      return { command, run };
    });
  const removeFinished = vi.fn();
  render(
    <TooltipProvider>
      <PullRequestHeaderActions
        commands={commands}
        refreshing={refreshing}
        removeFinished={{
          menuLabel: "Remove closed pull requests",
          availability: finished,
          run: removeFinished,
        }}
      />
    </TooltipProvider>,
  );
  return { runs, removeFinished };
}

const openMenu = () => {
  fireEvent.keyDown(screen.getByRole("button", { name: "Pull request actions" }), { key: "Enter" });
  return screen.getByRole("menu");
};
const itemNames = (menu: HTMLElement) =>
  within(menu)
    .getAllByRole("menuitem")
    .map((item) => item.textContent);

describe("Pull request actions", () => {
  it("shows Refresh pull request before the menu, which leads with its links, then its removals", () => {
    renderActions();
    const refresh = screen.getByRole("button", { name: "Refresh pull request" });
    const menuTrigger = screen.getByRole("button", { name: "Pull request actions" });
    // Refresh comes first, right before the menu.
    expect(refresh.compareDocumentPosition(menuTrigger)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    const menu = openMenu();
    const names = itemNames(menu);
    expect(names).not.toContain("Refresh pull request");
    expect(names[0]).toBe("Open on GitHub");
    expect(names).toContain("Copy GitHub link");
    expect(names.slice(-2)).toEqual(["Remove from this session", "Remove closed pull requests"]);
    // Links, opening, copying and removals: a separator between each group.
    expect(within(menu).getAllByRole("separator").length).toBeGreaterThanOrEqual(2);
  });

  it("says nothing and keeps the refresh glyph still while no refresh runs", () => {
    renderActions();
    expect(screen.queryByRole("status")).toBeNull();
    const refresh = screen.getByRole("button", { name: "Refresh pull request" });
    expect(refresh).toBeEnabled();
    expect(refresh.querySelector("svg")).not.toHaveClass("animate-spin");
  });

  it("refreshes this pull request from its button", () => {
    const { runs } = renderActions();
    fireEvent.click(screen.getByRole("button", { name: "Refresh pull request" }));
    expect(runs.get("refresh")).toHaveBeenCalledTimes(1);
  });

  it("says a refresh is running, spinning its button, which waits to refresh again", () => {
    renderActions({
      refreshing: true,
      refresh: unavailableBecause(REFRESHING_PULL_REQUEST_REASON),
    });
    expect(screen.getByRole("status")).toHaveTextContent("Refreshing…");
    expect(screen.getByRole("status")).toHaveClass("sr-only");
    const refresh = screen.getByRole("button", { name: "Refresh pull request" });
    // Marked unavailable but still focusable, so a refresh started from the keyboard keeps focus.
    expect(refresh).toHaveAttribute("aria-disabled", "true");
    expect(refresh).toBeEnabled();
    // Its own glyph spins, so the header's actions keep their width.
    expect(refresh.querySelectorAll("svg")).toHaveLength(1);
    expect(refresh.querySelector("svg")).toHaveClass("animate-spin");
    // The menu keeps its glyph and its other actions.
    const trigger = screen.getByRole("button", { name: "Pull request actions" });
    expect(trigger.querySelector("svg")).not.toHaveClass("animate-spin");
    expect(trigger).toBeEnabled();
  });

  it("says why it can't refresh, keeping focus, and runs nothing while it can't", async () => {
    const { runs } = renderActions({ refresh: unavailableBecause(REFRESH_BLOCKED_REASON) });
    const refresh = screen.getByRole("button", { name: "Refresh pull request" });
    expect(refresh).toHaveAttribute("aria-disabled", "true");
    refresh.focus();
    expect(refresh).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(REFRESH_BLOCKED_REASON);
    fireEvent.click(refresh);
    expect(runs.get("refresh")).not.toHaveBeenCalled();
  });

  it("offers no refresh button where the pull request can't be refreshed", () => {
    renderActions({ refresh: HIDDEN });
    expect(screen.queryByRole("button", { name: "Refresh pull request" })).toBeNull();
  });

  it("removes this pull request, or the session's merged and closed ones", async () => {
    const { runs, removeFinished } = renderActions();
    fireEvent.click(within(openMenu()).getByRole("menuitem", { name: "Remove from this session" }));
    expect(runs.get("remove")).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    fireEvent.click(
      within(openMenu()).getByRole("menuitem", { name: "Remove closed pull requests" }),
    );
    expect(removeFinished).toHaveBeenCalledTimes(1);
  });

  it("stays usable where neither removal can run: its links still can", () => {
    renderActions({
      removal: "hidden",
      finished: unavailableBecause("No merged or closed pull requests to remove."),
    });
    const menu = openMenu();
    expect(within(menu).getByRole("menuitem", { name: "Open on GitHub" })).not.toHaveAttribute(
      "aria-disabled",
    );
    expect(
      within(menu).getByRole("menuitem", { name: "Remove closed pull requests" }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("is disabled only when nothing in it can run", () => {
    render(
      <TooltipProvider>
        <PullRequestHeaderActions commands={[]} refreshing={false} removeFinished={null} />
      </TooltipProvider>,
    );
    expect(screen.getByRole("button", { name: "Pull request actions" })).toBeDisabled();
  });
});

describe("a refresh that didn't go through", () => {
  it("says why under the header, with Try again", () => {
    const tryAgain = vi.fn();
    const { rerender } = render(
      <PullRequestRefreshNotice
        failure={{ kind: "failed", message: "GitHub didn't answer." }}
        refreshing={false}
        onTryAgain={tryAgain}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t refresh this pull request: GitHub didn't answer.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(tryAgain).toHaveBeenCalledTimes(1);
    rerender(
      <PullRequestRefreshNotice failure={{ kind: "timed-out" }} refreshing onTryAgain={tryAgain} />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Refreshing this pull request is taking longer than it should.",
    );
    expect(screen.getByRole("button", { name: "Try again" })).toBeDisabled();
    rerender(<PullRequestRefreshNotice failure={null} refreshing={false} onTryAgain={tryAgain} />);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
