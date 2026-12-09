import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { LazyPullRequestPanel } from "./LazyPullRequestPanel";

vi.mock("./PullRequestPanel", () => ({
  PullRequestPanel: ({ conversationId }: { conversationId: string }) => (
    <div data-testid="github-panel">{conversationId}</div>
  ),
}));

it("shows the panel's loading message until its code loads, then the panel", async () => {
  render(<LazyPullRequestPanel conversationId="conv_1" />);
  expect(screen.getByText("Loading pull requests…")).toBeInTheDocument();
  expect(await screen.findByTestId("github-panel")).toHaveTextContent("conv_1");
  expect(screen.queryByText("Loading pull requests…")).not.toBeInTheDocument();
});
