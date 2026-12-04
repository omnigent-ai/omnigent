import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { ProjectTicket } from "@/lib/projectTicketsApi";
import type * as SessionsApi from "@/lib/sessionsApi";

import { TicketApprovalBadge, TicketApprovalBox, ticketApprovals } from "./TicketApprovals";

const approve = vi.fn((..._args: unknown[]) => Promise.resolve({ queued: false }));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  approve: (...args: unknown[]) => approve(...args),
}));

function elicitation(id: string, extra: Record<string, unknown> = {}) {
  return {
    type: "response.elicitation_request",
    elicitation_id: id,
    method: "elicitation/create",
    params: {
      mode: "url",
      message: "Agent wants to create scheduled task 'Weekly'. Approve?",
      requestedSchema: {},
      phase: "tool_call",
      policy_name: "__ask_on_scheduled_task_change",
      content_preview: '{"name": "Weekly"}',
      ...extra,
    },
  };
}

function ticket(pending: ProjectTicket["pending_approvals"], paused: string[] = []): ProjectTicket {
  return {
    id: "t1",
    project_id: "p1",
    title: "Weekly telemetry",
    description: "",
    stage_id: "open",
    labels: [],
    latest_update: "",
    comment_count: 0,
    created_at: 1,
    updated_at: 1,
    pending_approvals: pending,
    paused_sessions: paused,
  } as unknown as ProjectTicket;
}

function renderWithClient(node: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const NAMES: Record<string, string> = { role: "Analytics Engineer", reviewer: "Reviewer" };

function pausedLines() {
  const list = screen.queryByTestId("ticket-paused-agents");
  return list ? within(list).getAllByRole("link") : [];
}

describe("ticket approvals", () => {
  it("parses each prompt once and resolves a mirrored sub-agent prompt on its own session", () => {
    const mirrored = elicitation("e2", { target_session_id: "child" });
    const approvals = ticketApprovals(
      ticket([
        { session_id: "role", event: elicitation("e1") },
        { session_id: "role", event: mirrored },
        { session_id: "other", event: elicitation("e1") },
        { session_id: "role", event: { type: "not-an-elicitation" } },
      ]),
    );
    expect(approvals.map((a) => [a.elicitation.elicitationId, a.resolveSessionId])).toEqual([
      ["e1", "role"],
      ["e2", "child"],
    ]);
  });

  it("marks the card only while an approval is waiting", () => {
    const { rerender } = renderWithClient(
      <TicketApprovalBadge ticket={ticket([{ session_id: "role", event: elicitation("e1") }])} />,
    );
    expect(screen.getByTestId("ticket-approval-needed")).toHaveTextContent("Approval needed");
    rerender(<TicketApprovalBadge ticket={ticket([])} />);
    expect(screen.queryByTestId("ticket-approval-needed")).toBeNull();
  });

  it("answers the prompt from the ticket", async () => {
    renderWithClient(
      <TicketApprovalBox
        ticket={ticket([{ session_id: "role", event: elicitation("e1") }])}
        sessionName={(id) => (id === "role" ? "Analytics Engineer" : null)}
      />,
    );
    expect(screen.getByTestId("ticket-approvals")).toHaveTextContent(
      "Analytics Engineer is waiting for your answer",
    );
    fireEvent.click(screen.getByRole("button", { name: /approve/i }));
    await waitFor(() =>
      expect(approve).toHaveBeenCalledWith(
        "role",
        "e1",
        expect.objectContaining({ action: "accept" }),
      ),
    );
  });

  it("shows one line, not the prompt, for an agent paused on an approval about other work", () => {
    const paused = ticket([], ["role"]);
    renderWithClient(
      <>
        <TicketApprovalBadge ticket={paused} />
        <TicketApprovalBox ticket={paused} sessionName={(id) => NAMES[id] ?? null} />
      </>,
    );
    expect(screen.queryByTestId("ticket-approvals")).toBeNull();
    expect(screen.queryByTestId("ticket-approval-needed")).toBeNull();
    const [line, ...rest] = pausedLines();
    expect(rest).toEqual([]);
    expect(line).toHaveTextContent("Analytics Engineer is paused on an approval");
    expect(line).toHaveTextContent("Open chat");
    expect(line).toHaveAttribute("href", "/c/role");
  });

  it("shows a prompt naming the ticket in full, without a second line for its agent", () => {
    renderWithClient(
      <TicketApprovalBox
        ticket={ticket([{ session_id: "role", event: elicitation("e1") }], ["role"])}
        sessionName={(id) => NAMES[id] ?? null}
      />,
    );
    expect(screen.getByTestId("ticket-approvals")).toHaveTextContent(
      "Analytics Engineer is waiting for your answer",
    );
    expect(pausedLines()).toEqual([]);
  });

  it("lists each paused agent once, naming one without a role generically", () => {
    renderWithClient(
      <TicketApprovalBox
        ticket={ticket([], ["role", "reviewer", "role", "worker"])}
        sessionName={(id) => NAMES[id] ?? null}
      />,
    );
    const lines = pausedLines();
    expect(lines.map((line) => line.getAttribute("href"))).toEqual([
      "/c/role",
      "/c/reviewer",
      "/c/worker",
    ]);
    expect(lines[1]).toHaveTextContent("Reviewer is paused on an approval");
    expect(lines[2]).toHaveTextContent("An agent is paused on an approval");
  });
});
