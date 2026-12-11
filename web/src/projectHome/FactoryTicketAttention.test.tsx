// Routed asks must never make another person's question look like the viewer's approval.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import type { Ticket, TicketAsk } from "@/lib/factoryApi";
import type * as IdentityModule from "@/lib/identity";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { TicketCard } from "./FactoryTicketCards";
import { FactoryTicketDecision } from "./FactoryTicketDecisionPanel";
import { askAttentionText } from "./factoryTicketDecision";

const VIEWER = "viewer@example.test";
const OTHER = "pat@example.test";
const THIRD = "sam.lee@example.test";
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof IdentityModule>()),
  getCurrentUserId: () => VIEWER,
  subscribeIdentity: () => () => {},
}));

const question: TicketAsk = {
  reason: "question",
  responders: [VIEWER],
  raised_by_user_id: OTHER,
  position: 3,
  question: "Which layout?\nA. Compact\nB. Spacious",
};
const ticket: Ticket = {
  id: "ticket",
  title: "Choose the layout",
  description: "",
  stage_id: "open",
  labels: [{ key: "needs-human", value: "" }],
  requested_by: VIEWER,
  latest_update: null,
  comment_count: 1,
  last_position: 3,
  updated_at: 1,
};

function Attention({
  ask,
  post,
}: {
  ask: Ticket["ask"];
  post: (text: string) => Promise<unknown>;
}) {
  const answer = useMutation({ mutationFn: post });
  return (
    <>
      <CardStatusProvider projectId="project" enabled visible={false}>
        <TicketCard ticket={{ ...ticket, ask }} unread={false} cancelled={false} selected={false} />
      </CardStatusProvider>
      {ask && (
        <FactoryTicketDecision
          ask={ask}
          viewerId={VIEWER}
          identities={undefined}
          canAnswer
          answer={answer}
        />
      )}
    </>
  );
}

it.each([
  [question, "Question for you", true],
  [{ ...question, responders: [OTHER] }, "Question · Waiting on a person", false],
  [
    { ...question, responders: [OTHER], raised_by_user_id: null },
    "Question · Waiting on Pat",
    false,
  ],
  [{ ...question, reason: "risk-ok" }, "Your sign-off is needed", true],
  [
    { ...question, reason: "risk-ok", responders: [OTHER], raised_by_user_id: null },
    "Sign-off · Waiting on Pat",
    false,
  ],
])("keeps the audience and kind explicit: %s", (ask, title, needsViewer) => {
  const post = vi.fn(async () => ({}));
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <Attention ask={ask} post={post} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const card = screen.getByTestId("factory-ticket-card");
  const detail = screen.getByRole("region", { name: title });
  expect(card).toHaveTextContent(title);
  expect(within(card).getByRole("img", { name: title })).toBeInTheDocument();
  expect(detail).toHaveTextContent("Which layout?");
  expect(card.classList.contains("border-brand-accent/60!")).toBe(needsViewer);
  const mayReply = needsViewer && ask.reason === "question";
  expect(within(detail).queryAllByRole("button").length > 0).toBe(mayReply);
  if (ask.reason !== "question") expect(detail).toHaveTextContent("Required sign-off: risk-ok");
  expect(screen.queryByRole("button", { name: /approve|decline/i })).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it("retains the ask after a comment until the server clears it, then removes attention", async () => {
  const post = vi.fn(async () => ({}));
  const client = new QueryClient();
  const view = (ask: Ticket["ask"]) => (
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <Attention ask={ask} post={post} />
      </QueryClientProvider>
    </MemoryRouter>
  );
  const rendered = render(view(question));
  fireEvent.click(screen.getByRole("button", { name: "A. Compact" }));
  await waitFor(() => expect(post).toHaveBeenCalledWith("Decision: A. Compact", expect.anything()));
  await screen.findByText("Answer posted.");
  expect(screen.getByRole("region", { name: "Question for you" })).toBeInTheDocument();
  expect(screen.getByTestId("factory-card-needs-you")).toBeInTheDocument();
  rendered.rerender(view(null));
  expect(screen.queryByRole("region")).toBeNull();
  expect(screen.queryByTestId("factory-card-needs-you")).toBeNull();
  expect(screen.getByTestId("factory-ticket-card")).not.toHaveClass("border-brand-accent/60!");
  rendered.rerender(view(undefined));
  expect(screen.queryByTestId("factory-card-needs-you")).toBeNull();
  expect(screen.getByTestId("factory-label-needs")).toHaveTextContent("Needs a person");
});

it("does not identify an unknown viewer or an ask's author as its responder", () => {
  expect(askAttentionText(question, null)).toBe("Question · Waiting on Viewer");
  expect(askAttentionText({ ...question, raised_by_user_id: VIEWER }, VIEWER)).toBe(
    "Question · Waiting on a person",
  );
});

// The "for" line names the ask's responders, never the ticket's requester or the asker.
it.each([
  ["only the viewer", [VIEWER], "From Pat"],
  ["the viewer and another person", [VIEWER, THIRD], "From Pat, for you and Sam Lee"],
  [
    "the viewer, another person and the asker",
    [VIEWER, THIRD, OTHER],
    "From Pat, for you and Sam Lee",
  ],
] as const)("names who the question waits on: %s", (_case, responders, line) => {
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <Attention ask={{ ...question, responders: [...responders] }} post={vi.fn()} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const detail = screen.getByRole("region", { name: "Question for you" });
  expect(
    within(detail)
      .getByText(/^From /)
      .textContent?.split(" · ")[0],
  ).toBe(line);
});

it("names nobody on a question that waits on no one", () => {
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <Attention ask={{ ...question, responders: [] }} post={vi.fn()} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const detail = screen.getByRole("region", { name: "Question · Waiting on a person" });
  expect(detail).not.toHaveTextContent(/\bfor\b/);
});
