import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { TicketPullRequestRead, TicketPullRequestStatus } from "@/lib/factoryApi";
import { pullRequestStatusPresentation } from "@/lib/pullRequestStatus";
import { TicketPullRequestLink } from "./TicketPullRequestLink";

afterEach(cleanup);

const url = "https://github.com/example/repo/pull/7";
const status: TicketPullRequestStatus = {
  url,
  state: "OPEN",
  is_draft: false,
  merge_state_status: null,
  checks: { failing: 0, pending: 0, total: 0 },
};

describe("TicketPullRequestLink", () => {
  it.each([false, true])("updates the icon and link for a merged PR (compact: %s)", (compact) => {
    const { rerender } = render(
      <TicketPullRequestLink
        url={url}
        parsed={new URL(url)}
        status={{ ...status, state: "MERGED" }}
        compact={compact}
      />,
    );
    const link = screen.getByRole("link");
    const purpleClasses = pullRequestStatusPresentation("merged").className.split(" ");
    expect(link.querySelector(".lucide-git-merge")).toHaveClass(...purpleClasses);
    expect(link).toHaveClass(...purpleClasses);
    expect(link.querySelector(".lucide-git-pull-request")).toBeNull();
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveTextContent("example/repo #7");

    rerender(
      <TicketPullRequestLink url={url} parsed={new URL(url)} status={status} compact={compact} />,
    );
    expect(link.querySelector(".lucide-git-pull-request")).toHaveClass("text-muted-foreground");
    expect(link.querySelector(".lucide-git-merge")).toBeNull();
    expect(link).toHaveClass("text-foreground");
    for (const className of purpleClasses) expect(link).not.toHaveClass(className);
  });

  it.each<[string, TicketPullRequestRead | undefined]>([
    ["open", status],
    ["draft", { ...status, is_draft: true }],
    ["closed", { ...status, state: "CLOSED" }],
    ["unavailable", { url, availability: "unavailable", reason: "inaccessible" }],
    ["unknown", undefined],
  ])("keeps the existing neutral PR icon for %s status", (_, value) => {
    render(<TicketPullRequestLink url={url} parsed={new URL(url)} status={value} />);
    const link = screen.getByRole("link");
    expect(link.querySelector(".lucide-git-pull-request")).toHaveClass("text-muted-foreground");
    expect(link.querySelector(".lucide-git-merge")).toBeNull();
    expect(link).toHaveClass("text-foreground");
  });
});
