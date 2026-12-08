import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import { OpenSessionPageProvider } from "@/shell/OpenSessionPageContext";

import {
  SESSION_FREE_PULL_REQUEST_TITLE,
  SessionFreePullRequestState,
  subAgentPullRequestTitle,
} from "./SessionFreePullRequestState";

it("says the PR isn't linked here, with no link when no session linked it", () => {
  render(<SessionFreePullRequestState linkingSession={null} />);
  expect(screen.getByRole("status")).toHaveTextContent(SESSION_FREE_PULL_REQUEST_TITLE);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("opens the session that linked the PR", async () => {
  const openSessionPage = vi.fn();
  render(
    <OpenSessionPageProvider value={openSessionPage}>
      <SessionFreePullRequestState linkingSession={{ id: "conv_auth", name: "auth-fix" }} />
    </OpenSessionPageProvider>,
  );
  expect(screen.getByRole("status")).toHaveTextContent(SESSION_FREE_PULL_REQUEST_TITLE);
  await userEvent.click(screen.getByRole("button", { name: "Open auth-fix" }));
  expect(openSessionPage).toHaveBeenCalledWith("conv_auth");
});

it("says which sub-agent linked the PR, opens that session, and links the PR on GitHub", async () => {
  const openSessionPage = vi.fn();
  const prUrl = "https://github.com/acme/app/pull/7";
  const subAgent = { id: "conv_child", name: "parser-fix" };
  render(
    <OpenSessionPageProvider value={openSessionPage}>
      <SessionFreePullRequestState
        linkingSession={subAgent}
        title={subAgentPullRequestTitle(subAgent)}
        githubUrl={prUrl}
      />
    </OpenSessionPageProvider>,
  );
  expect(screen.getByRole("status")).toHaveTextContent("parser-fix linked this pull request.");
  expect(screen.queryByText(SESSION_FREE_PULL_REQUEST_TITLE)).toBeNull();
  const github = screen.getByRole("link", { name: "Open on GitHub" });
  expect(github).toHaveAttribute("href", prUrl);
  expect(github).toHaveAttribute("target", "_blank");
  await userEvent.click(screen.getByRole("button", { name: "Open parser-fix" }));
  expect(openSessionPage).toHaveBeenCalledWith("conv_child");
  expect(screen.queryByRole("alert")).toBeNull();
});
