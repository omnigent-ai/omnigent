// Guards routed asks, authored question text, and answers from structured options only.
import type { ComponentProps } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { beforeAll, expect, it, vi } from "vitest";
import { factoryKeys, type Ticket, type TicketAsk } from "@/lib/factoryApi";
import { resolveIdentity } from "@/lib/identity";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { TicketCard } from "./FactoryTicketCards";
import { FactoryTicketDecision } from "./FactoryTicketDecisionPanel";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { useLoadedTicketPullRequests } from "./FactoryTicketPullRequests";
import { askAttentionText } from "./factoryTicketDecision";

const VIEWER = "viewer@example.test";
const OTHER = "pat@example.test";
const THIRD = "sam.lee@example.test";
beforeAll(async () => {
  const fetch = vi
    .spyOn(globalThis, "fetch")
    .mockResolvedValue(new Response(JSON.stringify({ user_id: VIEWER }), { status: 200 }));
  await resolveIdentity();
  fetch.mockRestore();
});

const question: TicketAsk = {
  reason: "question",
  responders: [VIEWER],
  raised_by_user_id: OTHER,
  position: 3,
  question: "Which layout?\nA. Compact\nB. Spacious",
  options: ["A. Compact", "B. Spacious"],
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

const NO_REPLY = () => undefined;

function Attention({
  ask,
  post,
  askText = null,
  onShowAsk,
  onReply = NO_REPLY,
}: {
  ask: Ticket["ask"];
  post: (text: string) => Promise<unknown>;
  askText?: string | null;
  onShowAsk?: (position: number) => void;
  onReply?: () => void;
}) {
  const answer = useMutation({ mutationFn: post });
  const linkedPullRequests = useLoadedTicketPullRequests("project", "ticket");
  return (
    <>
      <CardStatusProvider projectId="project" enabled visible={false}>
        <TicketCard ticket={{ ...ticket, ask }} unread={false} cancelled={false} selected={false} />
      </CardStatusProvider>
      {ask && (
        <FactoryTicketDecision
          projectId="project"
          ask={ask}
          linkedPullRequests={linkedPullRequests}
          viewerId={VIEWER}
          identities={undefined}
          canAnswer
          answer={answer}
          askText={askText}
          onShowAsk={onShowAsk}
          onReply={onReply}
        />
      )}
    </>
  );
}

it.each([
  [question, "Question for you", true],
  [{ ...question, responders: [] }, "Response needed", false],
  [{ ...question, reason: "risk-ok", responders: [] }, "Approval needed", false],
  [{ ...question, responders: [OTHER] }, "Response needed", false],
  [
    { ...question, responders: [OTHER], raised_by_user_id: null },
    "Question · Waiting on Pat",
    false,
  ],
  [{ ...question, reason: "risk-ok" }, "Your approval is needed", true],
  [
    {
      ...question,
      reason: "approved",
      responders: [VIEWER, OTHER],
      raised_by_user_id: null,
      deciders: [VIEWER],
    },
    "Your approval is needed",
    true,
  ],
  [
    {
      ...question,
      reason: "approved",
      responders: [OTHER, VIEWER],
      raised_by_user_id: null,
      deciders: [OTHER],
    },
    "Waiting for approval from Pat",
    false,
  ],
  [
    { ...question, reason: "approved", responders: [OTHER, VIEWER], raised_by_user_id: null },
    "Your approval is needed",
    true,
  ],
  [
    { ...question, reason: "risk-ok", responders: [OTHER], raised_by_user_id: null },
    "Waiting for approval from Pat",
    false,
  ],
])("keeps the audience and kind explicit: %s", (ask, title, needsViewer) => {
  const post = vi.fn(async () => ({}));
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <Attention ask={ask} post={post} onReply={vi.fn()} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const cardLink = screen.getByTestId("factory-ticket-card");
  const card = cardLink.parentElement!;
  const detail = screen.getByRole("region", { name: title });
  expect(cardLink).toHaveAccessibleName(ticket.title);
  expect(cardLink).toHaveAccessibleDescription(new RegExp(title));
  expect(within(card).getByRole("img", { name: title })).toBeInTheDocument();
  expect(detail).toHaveTextContent("Which layout?");
  expect(detail).toHaveClass("border-brand-accent/50", "bg-brand-accent/[0.06]");
  if (ask.raised_by_user_id) expect(detail).toHaveTextContent("From Pat");
  if (!needsViewer) expect(within(detail).queryByRole("button", { name: /reply/i })).toBeNull();
  expect(card.classList.contains("border-brand-accent/60!")).toBe(needsViewer);
  const mayReply = needsViewer && ask.reason === "question";
  expect(within(detail).queryAllByRole("button").length > 0).toBe(mayReply);
  // A short question shows whole, with no fold.
  expect(within(detail).queryByRole("button", { name: "Show more" })).toBeNull();
  if (ask.reason !== "question")
    expect(detail).toHaveTextContent(`Required approval: ${ask.reason}`);
  expect(screen.queryByRole("button", { name: /approve|decline/i })).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it.each([false, true])("keeps Reply primary with structured choices: %s", (hasOptions) => {
  const reply = vi.fn();
  const post = vi.fn(async () => ({}));
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <Attention
          ask={{ ...question, options: hasOptions ? question.options : [] }}
          post={post}
          onReply={reply}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const button = screen.getByRole("button", { name: "Reply" });
  expect(button).toHaveClass("bg-primary-cta");
  expect(button).not.toHaveClass("px-0");
  expect(button.parentElement).toHaveClass("flex", "items-center", "gap-2");
  fireEvent.click(button);
  expect(reply).toHaveBeenCalledOnce();
  expect(post).not.toHaveBeenCalled();
});

it.each([
  ["Question for you", [VIEWER]],
  ["Question · Waiting on Pat", [OTHER]],
])("renders question markdown and links through folding: %s", async (title, responders) => {
  const post = vi.fn(async () => ({}));
  const onShowAsk = vi.fn();
  const onCardClick = vi.fn();
  const client = new QueryClient();
  const linkedUrl = "https://github.com/example/repo-a/pull/42";
  const stored =
    "Read **bold** [the guide](https://example.test/guide) and https://example.test/check before #42, example/repo-a#42 and PR 42 or #99? `#42` [#42](https://example.test/existing)\nA. Compact\nB. Spacious";
  render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <div onClick={onCardClick}>
          <Attention
            ask={{ ...question, raised_by_user_id: null, responders, question: stored }}
            askText={stored + "\nFurther context."}
            post={post}
            onShowAsk={onShowAsk}
          />
        </div>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const detail = screen.getByRole("region", { name: title });
  expect(within(detail).getByText("bold")).toHaveAttribute("data-streamdown", "strong");
  expect(detail).not.toHaveTextContent("**");
  expect(within(detail).getAllByRole("link", { name: "#42" })).toHaveLength(1);
  await act(async () => {
    client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
      pages: [{ data: [{ url: linkedUrl }], next_cursor: "older" }],
      pageParams: [null],
    });
  });
  expect(within(detail).getAllByRole("link", { name: "#42" })).toHaveLength(1);
  expect(within(detail).queryByRole("link", { name: "42" })).toBeNull();
  expect.soft(within(detail).queryByRole("link", { name: "example/repo-a#42" })).toBeNull();
  await act(async () => {
    client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
      pages: [
        { data: [{ url: linkedUrl }], next_cursor: "older" },
        { data: [{ url: "https://github.com/example/repo-b/pull/42" }], next_cursor: null },
      ],
      pageParams: [null, "older"],
    });
  });
  expect(within(detail).getAllByRole("link", { name: "#42" })).toHaveLength(1);
  expect(within(detail).queryByRole("link", { name: "42" })).toBeNull();
  expect(within(detail).getByRole("link", { name: "example/repo-a#42" })).toHaveAttribute(
    "href",
    linkedUrl,
  );
  await act(async () => {
    client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
      pages: [
        { data: [{ url: linkedUrl }], next_cursor: "older" },
        {
          data: [{ url: linkedUrl }, { url: "javascript://example.test/example/project/pull/99" }],
          next_cursor: null,
        },
      ],
      pageParams: [null, "older"],
    });
  });
  await waitFor(() => expect(within(detail).getAllByRole("link", { name: "#42" })).toHaveLength(2));
  const qualified = within(detail).getByRole("link", { name: "example/repo-a#42" });
  expect(qualified).toHaveAttribute("href", linkedUrl);
  expect(qualified).toHaveAttribute("target", "_blank");
  expect(qualified).toHaveAttribute("rel", "noopener noreferrer");
  for (const expanded of [false, true]) {
    if (expanded) fireEvent.click(within(detail).getByRole("button", { name: "Show more" }));
    const guide = within(detail).getByRole("link", { name: "the guide" });
    expect(guide).toHaveAttribute("href", "https://example.test/guide");
    expect(
      within(detail).getByRole("link", { name: "https://example.test/check" }),
    ).toHaveAttribute("href", "https://example.test/check");
    expect(within(detail).queryByRole("link", { name: "#99" })).toBeNull();
    const references = within(detail).getAllByRole("link", { name: "#42" });
    expect(references.map((link) => link.getAttribute("href"))).toEqual([
      linkedUrl,
      "https://example.test/existing",
    ]);
    expect(detail.querySelector("code")).toHaveTextContent("#42");
    const toggle = within(detail).getByRole("button", {
      name: expanded ? "Show less" : "Show more",
    });
    guide.focus();
    expect(guide).toHaveFocus();
    onCardClick.mockClear();
    fireEvent.click(guide, { ctrlKey: true });
    // A resolved pull request link stays off the card's actions too.
    fireEvent.click(within(detail).getAllByRole("link", { name: "#42" })[0], { ctrlKey: true });
    expect(onCardClick).not.toHaveBeenCalled();
    expect(toggle).toHaveAttribute("aria-expanded", String(expanded));
    expect(onShowAsk).not.toHaveBeenCalled();
    expect(post).not.toHaveBeenCalled();
  }
  await act(async () => {
    client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
      pages: [{ data: [{ url: linkedUrl }], next_cursor: "older" }],
      pageParams: [null],
    });
  });
  expect
    .soft(
      within(detail)
        .getAllByRole("link")
        .map((link) => link.getAttribute("href")),
    )
    .toEqual([
      "https://example.test/guide",
      "https://example.test/check",
      "https://example.test/existing",
    ]);
  await act(async () => {
    client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
      pages: [
        {
          data: [{ url: linkedUrl }, { url: "https://github.com/example/repo-b/pull/42" }],
          next_cursor: null,
        },
      ],
      pageParams: [null],
    });
  });
  await waitFor(() => expect(within(detail).getAllByRole("link", { name: "#42" })).toHaveLength(1));
});

it.each([
  {
    scenario: "an Azure DevOps URL with a bare reference only",
    url: "https://dev.azure.com/someorg/team/_git/somerepo/pullrequest/42",
    responders: [VIEWER],
    text: "Review #42, someorg/somerepo#42, team/somerepo#42 and PR 42 before #99?",
    links: ["#42"],
    plain: ["someorg/somerepo#42", "team/somerepo#42", "PR 42", "#99"],
  },
  {
    scenario: "repo-qualified and word references",
    url: "https://github.com/example/project/pull/73",
    responders: [OTHER],
    text: "Review Example/Project#73, example/PROJECT#73, other/project#73, PR 73 and PR #73 before PR 99?",
    links: ["Example/Project#73", "example/PROJECT#73", "73", "#73"],
    plain: ["other/project#73", "PR 99"],
  },
  {
    scenario: "a stem before cut choices",
    url: "https://github.com/example/project/pull/42",
    responders: [VIEWER],
    text: ("Which layout? See #42\nA. Compact\nB. " + "Spacious ".repeat(60)).slice(0, 500),
    links: ["#42"],
    plain: [],
  },
  ...["example/repo.test", "docs/project"].map((repository) => ({
    scenario: repository,
    url: `https://github.com/${repository}/pull/42`,
    responders: [VIEWER],
    text: `${repository}#42`,
    links: [`${repository}#42`],
    plain: [],
  })),
])(
  "links only the ticket's cached pull requests from $scenario",
  async ({ url, responders, text, links, plain }) => {
    const client = new QueryClient();
    render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <Attention ask={{ ...question, responders, question: text }} post={vi.fn()} />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    const detail = screen.getByTestId(
      responders.includes(VIEWER) ? "factory-ticket-decision" : "factory-ticket-waiting",
    );
    expect(within(detail).queryAllByRole("link")).toHaveLength(0);
    await act(async () => {
      client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
        pages: [{ data: [{ url }], next_cursor: null }],
        pageParams: [null],
      });
    });
    for (const name of links) {
      expect(within(detail).getByRole("link", { name })).toHaveAttribute("href", url);
    }
    for (const name of plain) {
      expect(detail).toHaveTextContent(name);
      expect(within(detail).queryByRole("link", { name })).toBeNull();
    }
  },
);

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
  expect(screen.getByTestId("factory-ticket-card").parentElement).not.toHaveClass(
    "border-brand-accent/60!",
  );
  rendered.rerender(view(undefined));
  expect(screen.queryByTestId("factory-card-needs-you")).toBeNull();
  expect(screen.getByTestId("factory-label-needs")).toHaveTextContent("Needs a person");
});

// Following See the full ask links the page to the ask's position, as the ticket panel does.
function LinkedAsk({ ask, askText }: { ask: TicketAsk; askText: string | null }) {
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <>
      <Attention
        ask={ask}
        post={vi.fn(async () => ({}))}
        askText={askText}
        onShowAsk={(position) => navigate({ search: `?event=${position}` })}
      />
      <output data-testid="location">{location.search}</output>
    </>
  );
}

const renderAsk = (ask: TicketAsk, askText: string | null = null) =>
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <LinkedAsk ask={ask} askText={askText} />
      </QueryClientProvider>
    </MemoryRouter>,
  );

// Cut detection reads the server's stored copy, counted in code points as the server counts,
// so trimming or UTF-16 pairs can't change whether it folds.
it.each([
  ["500 characters ending in a space", "Pick a window. ".repeat(40).slice(0, 500), true],
  ["499 characters", "Pick a window. ".repeat(40).slice(0, 499), false],
  ["259 code points but 509 UTF-16 units", "Approve? " + "😀".repeat(250), false],
])("offers the rest of a stored question of %s only when it hit the cap", (_case, stored, more) => {
  renderAsk({ ...question, question: stored });
  const detail = screen.getByRole("region", { name: "Question for you" });
  const showMore = within(detail).queryByRole("button", { name: "Show more" });
  expect(showMore !== null).toBe(more);
  expect(detail.textContent?.includes("…")).toBe(more);
  // Short or long, an ask with a position links to it.
  fireEvent.click(within(detail).getByRole("button", { name: "See the full ask" }));
  expect(screen.getByTestId("location")).toHaveTextContent("?event=3");
  if (!showMore) return;
  fireEvent.click(showMore);
  expect(detail).toHaveTextContent("The rest of this question hasn’t loaded here.");
});

// Structured buttons leave authored choice lines readable when a cut ask expands.
const emptyStemAsk = `Reply with A or B.\nA. Compact\nB. ${"Spacious ".repeat(60)}Tail retained only in the full comment.`;
it.each([
  [
    "with question text",
    "Which layout?\nA. Compact\nB. Spacious, with room for two panes side by side",
    40,
    "B. Spacious, with room for two panes side by side",
  ],
  ["with only choices", emptyStemAsk, 500, "Tail retained only in the full comment."],
  [
    "with a later line repeating a choice",
    `Which layout?\nA. Compact\nB. Spacious\n${"Background detail. ".repeat(30)}\nB. Spacious: Preserve a rollback window before choosing this option.`,
    500,
    "B. Spacious: Preserve a rollback window before choosing this option.",
  ],
  [
    "with a repeated choice inside the stored copy",
    `Which layout?\nA. Compact\nB. Spacious\nB. Spacious: Preserve a rollback window.\n${"Background detail. ".repeat(30)}Tail retained only in the full comment.`,
    500,
    "Tail retained only in the full comment.",
  ],
])(
  "keeps a choice that continues past the stored cut readable when expanded, %s",
  (_case, whole, cut, tail) => {
    const stored = Array.from(whole).slice(0, cut).join("");
    renderAsk({ ...question, question: stored }, whole);
    const detail = screen.getByRole("region", { name: "Question for you" });
    expect(detail).not.toHaveTextContent(tail);
    const repeatsInStored = stored.includes("rollback window.");
    if (repeatsInStored)
      expect(detail).toHaveTextContent("B. Spacious: Preserve a rollback window.");
    const showMore = within(detail).getByRole("button", { name: "Show more" });
    fireEvent.click(showMore);
    const folded = document.getElementById(showMore.getAttribute("aria-controls")!)!;
    expect(folded).toHaveTextContent(tail);
    // Authored choice lines and repeated choices remain in the question.
    expect(folded).toHaveTextContent("A. Compact");
    if (whole.includes("rollback window")) {
      expect(folded).toHaveTextContent("B. Spacious: Preserve a rollback window");
      expect(folded).toHaveTextContent("B. Spacious");
    }
  },
);

// A new ask replacing an expanded one starts folded, so it can't claim a remainder it lacks,
// on the viewer's card and on the card for an ask that waits on someone else.
it.each([
  ["for the viewer", [VIEWER], "factory-ticket-decision"],
  ["waiting on someone else", [OTHER], "factory-ticket-waiting"],
])("starts a replacing ask folded %s", (_case, responders, testId) => {
  const client = new QueryClient();
  client.setQueryData(factoryKeys.ticketPullRequests("project", "ticket"), {
    pages: [{ data: [{ url: "https://github.com/example/project/pull/42" }], next_cursor: null }],
    pageParams: [null],
  });
  const view = (ask: TicketAsk) => (
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <LinkedAsk ask={ask} askText={null} />
      </QueryClientProvider>
    </MemoryRouter>
  );
  const long = {
    ...question,
    responders,
    question: ("Context. ".repeat(55) + "x #4242").slice(0, 500),
  };
  const rendered = render(view(long));
  expect.soft(within(screen.getByTestId(testId)).queryByRole("link", { name: "#42" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show more" }));
  expect.soft(within(screen.getByTestId(testId)).queryByRole("link", { name: "#42" })).toBeNull();
  expect(screen.getByText(/The rest of this question hasn’t loaded here/)).toBeInTheDocument();
  rendered.rerender(view({ ...question, responders, question: "Ship it?", position: 7 }));
  const detail = screen.getByTestId(testId);
  expect(detail).toHaveTextContent("Ship it?");
  expect(within(detail).queryByRole("button", { name: /Show (more|less)/ })).toBeNull();
  expect(detail).not.toHaveTextContent("hasn’t loaded");
  // A new ask repeating the old one's long text is still a new ask, so it starts folded too.
  rendered.rerender(view(long));
  fireEvent.click(screen.getByRole("button", { name: "Show more" }));
  rendered.rerender(view({ ...long, position: 9 }));
  expect(screen.getByRole("button", { name: "Show more" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
});

it("does not identify an unknown viewer or an ask's author as its responder", () => {
  expect(askAttentionText(question, null)).toBe("Question · Waiting on Viewer");
  expect(askAttentionText({ ...question, raised_by_user_id: VIEWER }, VIEWER)).toBe(
    "Response needed",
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
  const detail = screen.getByRole("region", { name: "Response needed" });
  expect(detail).not.toHaveTextContent(/\bfor\b/);
});

it("leaves pull request references as text when a caller supplies its own link component", () => {
  const ownLink = (props: ComponentProps<"a">) => <a data-testid="own-link" {...props} />;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <TicketMarkdown
          linkComponent={ownLink}
          linkedPullRequests={{ urls: ["https://github.com/example/repo/pull/12"], complete: true }}
        >
          {"See #12 and [the notes](https://example.test/notes)."}
        </TicketMarkdown>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.queryByRole("link", { name: "#12" })).toBeNull();
  expect(screen.getByText(/#12/)).toBeInTheDocument();
  expect(screen.getByTestId("own-link")).toHaveAccessibleName("the notes");
});

it.each([
  { case: "missing", options: undefined },
  { case: "empty", options: [] },
])("offers no inferred buttons when structured options are $case", ({ options }) => {
  renderAsk({ ...question, options, question: question.question + "\nI recommend A: smaller." });
  const detail = screen.getByRole("region", { name: "Question for you" });
  expect(within(detail).queryByTestId("factory-ticket-decision-options")).toBeNull();
  expect(detail).toHaveTextContent("A. Compact");
  expect(detail).toHaveTextContent("B. Spacious");
  expect(detail).toHaveTextContent("I recommend A: smaller.");
  expect(within(detail).getByRole("button", { name: "Reply" })).toBeInTheDocument();
});

it("renders structured choices even when the question lists different choices", async () => {
  const post = vi.fn(async () => ({}));
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <Attention
          ask={{
            ...question,
            options: ["Keep current", "Try another"],
            question: question.question + "\nI recommend A: smaller.",
          }}
          post={post}
        />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  const detail = screen.getByRole("region", { name: "Question for you" });
  expect(detail).toHaveTextContent("A. Compact");
  expect(detail).toHaveTextContent("B. Spacious");
  expect(detail).toHaveTextContent("I recommend A: smaller.");
  expect(within(detail).queryByTestId("factory-ticket-recommendation")).toBeNull();
  expect(screen.queryByRole("button", { name: "A. Compact" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Keep current" }));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith("Decision: Keep current", expect.anything()),
  );
});
