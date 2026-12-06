/**
 * Approval prompts parked on a ticket's linked sessions, shown on the ticket and its card.
 *
 * A prompt about the ticket's work shows in full, with the same approval card the Inbox
 * uses, and the board card says one is waiting. A linked agent paused on a prompt about
 * something else, such as its scheduled task, gets one line linking to its chat instead.
 */

import { useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, HandIcon } from "lucide-react";
import { useState } from "react";

import { ApprovalCard, type SubmitApprovalFn } from "@/components/blocks/ApprovalCard";
import type { ElicitationRequest } from "@/lib/events";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { Link } from "@/lib/routing";
import { approve } from "@/lib/sessionsApi";
import { getSessionSharePath } from "@/lib/shareLink";
import { parseEvent } from "@/lib/sse";

/** One parked prompt: the linked session it shows under and the one that resolves it. */
export interface TicketApproval {
  sessionId: string;
  resolveSessionId: string;
  elicitation: ElicitationRequest;
}

/** The ticket's parked prompts, parsed like the Inbox's and deduped by id. */
export function ticketApprovals(
  ticket: Pick<ProjectTicket, "pending_approvals">,
): TicketApproval[] {
  const seen = new Set<string>();
  const approvals: TicketApproval[] = [];
  for (const { session_id: sessionId, event } of ticket.pending_approvals ?? []) {
    const parsed = parseEvent("response.elicitation_request", event);
    if (parsed === null || parsed.type !== "elicitation_request") continue;
    if (seen.has(parsed.elicitationId)) continue;
    seen.add(parsed.elicitationId);
    approvals.push({
      sessionId,
      resolveSessionId: parsed.targetSessionId ?? sessionId,
      elicitation: parsed,
    });
  }
  return approvals;
}

/** Linked sessions paused on an approval about other work, leaving out any shown in full. */
export function ticketPausedSessions(
  ticket: Pick<ProjectTicket, "pending_approvals" | "paused_sessions">,
): string[] {
  const shown = new Set(ticketApprovals(ticket).map((approval) => approval.sessionId));
  return [...new Set(ticket.paused_sessions ?? [])].filter((sessionId) => !shown.has(sessionId));
}

/** The card's marker that an approval is waiting on this ticket. */
export function TicketApprovalBadge({ ticket }: { ticket: ProjectTicket }) {
  const count = ticketApprovals(ticket).length;
  if (count === 0) return null;
  return (
    <span
      data-testid="ticket-approval-needed"
      title="An agent on this ticket is waiting for your approval. Open the ticket to answer."
      className="inline-flex w-fit items-center gap-1 rounded-full bg-amber-100 px-2 text-xs leading-5 font-medium text-amber-900 dark:bg-amber-950 dark:text-amber-200"
    >
      <HandIcon className="size-3" aria-hidden />
      {count === 1 ? "Approval needed" : `${count} approvals needed`}
    </span>
  );
}

interface Verdict {
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
}

/**
 * The ticket panel's approvals: each prompt about the ticket with Approve and Reject, as in
 * the Inbox, and one line for each agent paused on an approval about other work.
 */
export function TicketApprovalBox({
  ticket,
  sessionName,
}: {
  ticket: ProjectTicket;
  /** The linked session's display name, e.g. "Analytics Engineer". */
  sessionName: (sessionId: string) => string | null;
}) {
  const queryClient = useQueryClient();
  const [responded, setResponded] = useState<Record<string, Verdict>>({});
  const [failed, setFailed] = useState<string | null>(null);
  const approvals = ticketApprovals(ticket);
  const paused = ticketPausedSessions(ticket);
  if (approvals.length === 0 && paused.length === 0) return null;
  const submit =
    (approval: TicketApproval): SubmitApprovalFn =>
    (elicitationId, action, content, meta) => {
      if (responded[elicitationId]) return;
      setFailed(null);
      setResponded((previous) => ({ ...previous, [elicitationId]: { action, content } }));
      void approve(approval.resolveSessionId, elicitationId, {
        action,
        ...(content === undefined ? {} : { content }),
        ...(meta === undefined ? {} : { _meta: meta }),
      }).then(
        () => {
          void queryClient.invalidateQueries({ queryKey: ["project-tickets"] });
          void queryClient.invalidateQueries({ queryKey: ["conversations"] });
        },
        () => {
          setResponded(({ [elicitationId]: _dropped, ...rest }) => rest);
          setFailed("Couldn't send your answer. Try again, or answer it from the Inbox.");
        },
      );
    };
  const pausedLines = paused.length > 0 && (
    <ul
      aria-label="Agents paused on an approval"
      data-testid="ticket-paused-agents"
      className="-mx-2 flex flex-col"
    >
      {paused.map((sessionId) => {
        const name = sessionName(sessionId) ?? "An agent";
        return (
          <li key={sessionId}>
            <Link
              to={getSessionSharePath(encodeURIComponent(sessionId))}
              aria-label={`Open chat: ${name} is paused on an approval`}
              className="flex min-w-0 items-center gap-2 rounded-md px-2 py-1 text-sm text-muted-foreground transition-colors hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset"
            >
              <HandIcon
                aria-hidden
                className="size-4 shrink-0 text-amber-700 dark:text-amber-300"
              />
              <span className="min-w-0 flex-1 truncate">
                <span className="font-medium text-foreground">{name}</span> is paused on an approval
              </span>
              <span className="inline-flex shrink-0 items-center gap-0.5 text-xs font-medium">
                Open chat
                <ChevronRightIcon aria-hidden className="size-3.5" />
              </span>
            </Link>
          </li>
        );
      })}
    </ul>
  );
  if (approvals.length === 0) return pausedLines;
  return (
    <>
      <section
        aria-label="Approval needed"
        data-testid="ticket-approvals"
        className="space-y-2 rounded-lg border border-amber-300 bg-amber-50 p-3 dark:border-amber-800 dark:bg-amber-950/40"
      >
        <h3 className="flex items-center gap-1.5 text-ui font-semibold">
          <HandIcon className="size-4 text-amber-700 dark:text-amber-300" aria-hidden />
          Approval needed
        </h3>
        {approvals.map((approval) => {
          const { elicitation } = approval;
          const verdict = responded[elicitation.elicitationId];
          const name = sessionName(approval.sessionId);
          return (
            <div key={elicitation.elicitationId} className="space-y-1">
              {name && (
                <p className="text-xs text-muted-foreground">
                  {name} is waiting for your answer before it continues.
                </p>
              )}
              <ApprovalCard
                elicitationId={elicitation.elicitationId}
                message={elicitation.message}
                phase={elicitation.phase}
                policyName={elicitation.policyName}
                contentPreview={elicitation.contentPreview}
                requestedSchema={elicitation.requestedSchema}
                url={elicitation.url}
                terminalPrompt={elicitation.terminalPrompt === true}
                nativeDelivery={elicitation.nativeDelivery}
                status={verdict ? "responded" : "pending"}
                response={verdict ?? null}
                askUserQuestion={elicitation.askUserQuestion}
                exitPlanMode={elicitation.exitPlanMode}
                fileEdit={elicitation.fileEdit}
                codexCommand={elicitation.codexCommand}
                allowAllEdits={elicitation.allowAllEdits}
                allowAutoMode={elicitation.allowAutoMode}
                permissionDirectories={elicitation.permissionDirectories}
                rememberScope={elicitation.rememberScope}
                codexPersistModes={elicitation.codexPersistModes}
                agyPermission={elicitation.agyPermission}
                onSubmit={submit(approval)}
              />
            </div>
          );
        })}
        {failed && <p className="text-sm text-destructive">{failed}</p>}
      </section>
      {pausedLines}
    </>
  );
}
