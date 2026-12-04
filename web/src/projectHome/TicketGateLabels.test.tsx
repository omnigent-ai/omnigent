import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { githubCommitBase, TicketLabels } from "./TicketControls";
import { blockedCount, blockingLabel } from "./TicketShipBlocker";

const APPROVED = "6f3cdf49105bdf8aae5adc2723b3362162665fcb";
const OLDER = "a2a63b2e4d255cdb33a25724201272a66700762c";

describe("gate labels", () => {
  it("shows approved and verified as short SHAs, side by side, with the full SHA on hover", () => {
    render(
      <TicketLabels
        labels={[
          { key: "verified", value: APPROVED },
          { key: "kind", value: "ux" },
          { key: "approved", value: APPROVED },
        ]}
      />,
    );
    const approved = screen.getByTestId("ticket-gate-approved");
    const verified = screen.getByTestId("ticket-gate-verified");
    expect(approved).toHaveTextContent("approved6f3cdf4");
    expect(approved).toHaveAttribute("title", `approved ${APPROVED}`);
    expect(verified).toHaveTextContent("verified6f3cdf4");
    expect(approved.nextElementSibling).toBe(verified);
    expect(verified).not.toHaveTextContent("≠ approved");
  });

  it("links a merged ticket's sign-off SHAs to the project's commit, and only then", () => {
    const labels = [
      { key: "approved", value: APPROVED },
      { key: "verified", value: APPROVED },
    ];
    const { unmount } = render(<TicketLabels labels={labels} />);
    // Before it's merged the commit isn't upstream, so a link would 404.
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    unmount();
    render(<TicketLabels labels={labels} commitBase="https://github.com/acme/widgets/commit/" />);
    const links = screen.getAllByRole("link", { name: "Open commit 6f3cdf4 on GitHub" });
    expect(links).toHaveLength(2);
    for (const link of links) {
      expect(link).toHaveAttribute("href", `https://github.com/acme/widgets/commit/${APPROVED}`);
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveTextContent(/^6f3cdf4$/);
    }
  });

  it("leaves the SHA plain on a card and on a stale verification, even when merged", () => {
    const { unmount } = render(
      <TicketLabels
        compact
        commitBase="https://github.com/acme/widgets/commit/"
        labels={[{ key: "verified", value: APPROVED }]}
      />,
    );
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    unmount();
    render(
      <TicketLabels
        commitBase="https://github.com/acme/widgets/commit/"
        labels={[
          { key: "approved", value: APPROVED },
          { key: "verified", value: OLDER },
        ]}
      />,
    );
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.getByTestId("ticket-gate-verified").querySelector("a")).toBeNull();
  });

  it("reads the commit base only from a GitHub repository URL", () => {
    for (const url of [
      "https://github.com/acme/widgets",
      "https://github.com/acme/widgets.git",
      "https://github.com/acme/widgets/",
      "git@github.com:acme/widgets.git",
    ])
      expect(githubCommitBase(url)).toBe("https://github.com/acme/widgets/commit/");
    // Any other host, a deeper path or no repository at all keeps the SHA plain.
    for (const url of [
      null,
      undefined,
      "",
      "https://gitlab.com/acme/widgets",
      "https://github.com/acme",
      "https://github.com/acme/widgets/tree/main",
      "/srv/repos/widgets",
    ])
      expect(githubCommitBase(url)).toBeNull();
  });

  it("flags a verification that no longer matches the approved commit", () => {
    render(
      <TicketLabels
        labels={[
          { key: "approved", value: APPROVED },
          { key: "verified", value: OLDER },
        ]}
      />,
    );
    const verified = screen.getByTestId("ticket-gate-verified");
    expect(verified).toHaveTextContent("≠ approved");
    expect(verified).toHaveAttribute("title", `verified ${OLDER}, not the approved ${APPROVED}`);
  });

  it("keeps a non-SHA value as a plain label", () => {
    render(<TicketLabels labels={[{ key: "approved", value: "yes" }]} />);
    expect(screen.queryByTestId("ticket-gate-approved")).toBeNull();
    expect(screen.getByText("approved: yes")).toBeInTheDocument();
  });
});

describe("ship blocker", () => {
  const prefix = {
    pushable_sha: null,
    stop: { sha: APPROVED, ticket_id: "t1", reason: "Not verified yet" },
    blocked_verified_ticket_ids: ["t2", "t3"],
  };

  it("counts only for the blocking ticket", () => {
    expect(blockedCount(prefix, "t1")).toBe(2);
    expect(blockedCount(prefix, "t2")).toBe(0);
    expect(blockedCount(null, "t1")).toBe(0);
    expect(blockedCount({ ...prefix, stop: null }, "t1")).toBe(0);
    expect(blockedCount({ ...prefix, stop: { ...prefix.stop, ticket_id: null } }, "t1")).toBe(0);
  });

  it("reads in plain words", () => {
    expect(blockingLabel(1)).toBe("Blocking 1 Verified ticket from shipping");
    expect(blockingLabel(3)).toBe("Blocking 3 Verified tickets from shipping");
  });
});

describe("gate labels on a card", () => {
  it("shows one verified chip in place of approved and verified", () => {
    render(
      <TicketLabels
        compact
        labels={[
          { key: "kind", value: "fix" },
          { key: "approved", value: APPROVED },
          { key: "verified", value: APPROVED },
        ]}
      />,
    );
    expect(screen.queryByTestId("ticket-gate-approved")).toBeNull();
    // A card says it in words; the commit moves to the tooltip.
    const verified = screen.getByTestId("ticket-gate-verified");
    expect(verified).toHaveTextContent(/^Verified$/);
    expect(verified).toHaveAttribute("title", "Verified at commit 6f3cdf4");
    // The ticket's classification is left off cards.
    expect(screen.queryByText(/kind/)).toBeNull();
    expect(screen.queryByLabelText(/more label/)).toBeNull();
  });
});

describe("an approval on a card", () => {
  it("reads Reviewed, with the commit in the tooltip", () => {
    render(<TicketLabels compact labels={[{ key: "approved", value: APPROVED }]} />);
    const approved = screen.getByTestId("ticket-gate-approved");
    expect(approved).toHaveTextContent(/^Reviewed$/);
    expect(approved).toHaveAttribute("title", "Reviewed and approved at commit 6f3cdf4");
  });

  it("renders no empty row on a card whose only label is its kind", () => {
    const { container } = render(<TicketLabels compact labels={[{ key: "kind", value: "fix" }]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("keeps the kind label in the ticket panel", () => {
    render(<TicketLabels labels={[{ key: "kind", value: "fix" }]} />);
    expect(screen.getByText("kind: fix")).toBeInTheDocument();
  });
});

describe("ship blocker panel copy", () => {
  it("speaks to the person, not in the server's terms", async () => {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { TicketShipBlocker, BLOCKING_NEXT_STEP } = await import("./TicketShipBlocker");
    const client = new QueryClient();
    client.setQueryData(["project-tickets", "p1", "push-prefix"], {
      pushable_sha: null,
      stop: {
        sha: APPROVED,
        ticket_id: "t1",
        reason: "ticket `t1` is in `implemented`, not Verified",
      },
      blocked_verified_ticket_ids: ["t2", "t3"],
    });
    render(
      <QueryClientProvider client={client}>
        <TicketShipBlocker projectId="p1" ticketId="t1" variant="panel" />
      </QueryClientProvider>,
    );
    const signal = screen.getByTestId("ticket-ship-blocker");
    expect(signal).toHaveTextContent("Blocking 2 Verified tickets from shipping");
    expect(signal).toHaveTextContent(BLOCKING_NEXT_STEP);
    expect(signal).not.toHaveTextContent("`");
    expect(signal).not.toHaveAttribute("title");
  });

  it("tells a Verified ticket to land the rest rather than to verify it", async () => {
    const { blockingNextStep, BLOCKING_NEXT_STEP, BLOCKING_PARTIAL_STEP } =
      await import("./TicketShipBlocker");
    const prefix = {
      pushable_sha: null,
      stop: { sha: APPROVED, ticket_id: "t1", reason: "only part of it is on the branch" },
      blocked_verified_ticket_ids: ["t2"],
      tickets: [
        { ticket_id: "t1", verified: true },
        { ticket_id: "t2", verified: true },
      ],
    };
    expect(blockingNextStep(prefix, "t1")).toBe(BLOCKING_PARTIAL_STEP);
    const unverified = { ...prefix, tickets: [{ ticket_id: "t1", verified: false }] };
    expect(blockingNextStep(unverified, "t1")).toBe(BLOCKING_NEXT_STEP);
    expect(blockingNextStep({ ...prefix, tickets: undefined }, "t1")).toBe(BLOCKING_NEXT_STEP);
  });
});
