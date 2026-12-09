import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type * as identity from "@/lib/identity";
import { needsWhom } from "./ticketWaitingOn";
import { TicketLabels } from "./TicketControls";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof identity>()),
  getCurrentUserId: () => "kasey@example.com",
}));

const ask = (responders: string[], reason = "owner", raised_by_user_id: string | null = null) => ({
  reason,
  responders,
  raised_by_user_id,
});

describe("needsWhom", () => {
  it("says you, a named person, a group, or nothing once answered", () => {
    expect(needsWhom(ask(["kasey@example.com"]), "kasey@example.com")).toEqual({ kind: "you" });
    // Approvers are typed by hand, so letter case doesn't matter.
    expect(needsWhom(ask(["Kasey@Example.com"]), "kasey@example.com")).toEqual({ kind: "you" });
    expect(needsWhom(ask(["corey.zumar@example.com"]), "kasey@example.com")).toMatchObject({
      kind: "other",
      label: "Needs Corey",
      title: "Waiting on Corey Zumar",
    });
    expect(
      needsWhom(ask(["aaron@example.com", "corey@example.com"], "product-ok"), "kasey@example.com"),
    ).toMatchObject({ label: "Needs product approval" });
    expect(
      needsWhom(ask(["aaron@example.com", "corey@example.com"], "risk-ok"), "kasey@example.com"),
    ).toMatchObject({ label: "Needs risk sign-off" });
    // A plain question to several people names them rather than calling it a sign-off.
    expect(
      needsWhom(ask(["aaron@example.com", "corey@example.com"]), "kasey@example.com"),
    ).toMatchObject({ label: "Needs Aaron +1" });
    expect(needsWhom(null, "kasey@example.com")).toBeNull();
    expect(needsWhom(undefined, "kasey@example.com")).toBeUndefined();
  });

  it("isn't waiting on the person who raised the ask", () => {
    const raised = ask(
      ["Kasey@Example.com", "corey@example.com"],
      "product-ok",
      "kasey@example.com",
    );
    expect(needsWhom(raised, "kasey@example.com")).toMatchObject({ label: "Needs Corey" });
  });
});

describe("the needs-human tag", () => {
  const labels = [{ key: "needs-human", value: null }];

  it("reads Needs your input in the strong accent, or the person it waits on in grey", () => {
    const { unmount } = render(
      <TicketLabels labels={labels} compact waitingOn={ask(["kasey@example.com"])} />,
    );
    expect(screen.getByTestId("needs-you")).toHaveAccessibleName("Needs your input");
    expect(screen.getByTestId("needs-you")).toHaveClass("needs-you-tag");
    unmount();
    render(<TicketLabels labels={labels} compact waitingOn={ask(["corey@example.com"])} />);
    expect(screen.getByTestId("needs-other")).toHaveAccessibleName(/^Waiting on Corey/);
    expect(screen.getByTestId("needs-other")).toHaveClass("text-muted-foreground");
  });

  it("disappears once the ask is answered, and stays generic when routing is unknown", () => {
    const { unmount } = render(<TicketLabels labels={labels} compact waitingOn={null} />);
    expect(screen.queryByLabelText(/Needs/)).toBeNull();
    unmount();
    render(<TicketLabels labels={labels} compact />);
    expect(screen.getByRole("img", { name: "Needs response" })).toBeInTheDocument();
  });
});
