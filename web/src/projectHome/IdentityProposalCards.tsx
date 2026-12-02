import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  acceptIdentityProposal,
  dismissIdentityProposal,
  listIdentityProposals,
  type IdentityProposal,
} from "@/lib/projectsApi";
import { relativeTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import { TextLineDiff } from "./TextLineDiff";
import { projectRecordKey, useProjectRecord } from "./useProjectAgentSession";
import { projectIdentitiesKey } from "./useProjectIdentities";

/** The query key for a project's pending identity proposals. */
export function identityProposalsKey(projectId: string | null) {
  return ["identity-proposals", projectId] as const;
}

/** The project's pending persona and Lead-charter proposals, oldest first. */
export function useIdentityProposals(projectId: string | null) {
  const info = useServerInfo();
  const enabled = info !== "loading" && info.project_identity_proposals === true;
  return useQuery({
    queryKey: identityProposalsKey(projectId),
    queryFn: () => listIdentityProposals(projectId as string),
    enabled: projectId !== null && enabled,
    staleTime: 30_000,
  });
}

/** Whether the viewer owns the project, and so is the one who approves proposals. */
function useIsProjectOwner(projectId: string | null): boolean {
  const project = useProjectRecord(projectId).data;
  return project !== undefined && project.shared !== true;
}

/** How many proposals wait on the viewer: zero unless they own the project. */
export function usePendingIdentityProposals(projectId: string | null): number {
  const proposals = useIdentityProposals(projectId).data ?? [];
  return useIsProjectOwner(projectId) ? proposals.length : 0;
}

/** When an approved change takes effect, matching the Team dialog's footnotes. */
function applyTiming(proposal: IdentityProposal): string {
  if (proposal.identity_id === "orchestrator") {
    return "It applies on the Lead's next turn or session start.";
  }
  return proposal.identity_name
    ? `It applies from ${proposal.identity_name}'s next session.`
    : "It applies from the role's next session.";
}

/** What a proposal changes, e.g. "the Reviewer's instructions" or "the Lead's charter". */
function proposalTarget(proposal: IdentityProposal): string {
  if (proposal.identity_id === "orchestrator") return "the Lead's charter";
  return proposal.identity_name
    ? `${proposal.identity_name}'s instructions`
    : "a removed role's instructions";
}

function ProposalBody({ proposal }: { proposal: IdentityProposal }) {
  return (
    <>
      <p className="whitespace-pre-wrap text-sm" data-testid="identity-proposal-reason">
        {proposal.reason}
      </p>
      {proposal.current_instructions !== null && (
        <TextLineDiff
          before={proposal.current_instructions}
          after={proposal.instructions}
          testId="identity-proposal-diff"
        />
      )}
    </>
  );
}

/** One proposal: the full card for the owner, one quiet line with the diff behind a toggle for others. */
function IdentityProposalCard({
  projectId,
  proposal,
  owner,
  onAccepted,
  blockedReason,
}: {
  projectId: string;
  proposal: IdentityProposal;
  owner: boolean;
  onAccepted?: (proposal: IdentityProposal) => void;
  blockedReason?: string;
}) {
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const resolve = useMutation({
    mutationFn: (accept: boolean) =>
      (accept ? acceptIdentityProposal : dismissIdentityProposal)(projectId, proposal.id),
    onSuccess: (result) => {
      if (result.accepted) onAccepted?.(proposal);
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: identityProposalsKey(projectId) });
      void client.invalidateQueries({ queryKey: projectIdentitiesKey(projectId) });
      void client.invalidateQueries({ queryKey: projectRecordKey(projectId) });
      // The owner's note lands on the linked ticket and may answer its needs-human.
      void client.invalidateQueries({ queryKey: ["project-tickets", projectId] });
    },
  });
  const title = `Proposed change to ${proposalTarget(proposal)}`;
  const by = proposal.proposed_by ? `${proposal.proposed_by} · ` : "";
  const when = relativeTime(proposal.created_at * 1000);
  if (!owner) {
    return (
      <div
        className="flex flex-col gap-2 text-sm text-muted-foreground"
        data-testid="identity-proposal"
        data-owner={false}
      >
        <button
          type="button"
          aria-expanded={open}
          className="group flex cursor-pointer items-center gap-1.5 text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
          onClick={() => setOpen(!open)}
        >
          <ChevronRightIcon
            aria-hidden
            className={cn("size-3.5 shrink-0 transition-transform", open && "rotate-90")}
          />
          <span>
            <span className="text-foreground">{title}</span> · Waiting for the project owner ·{" "}
            <span className="underline-offset-2 group-hover:underline">
              {open ? "Hide change" : "Show change"}
            </span>
          </span>
        </button>
        {open && (
          <div className="flex flex-col gap-2 pl-5">
            <ProposalBody proposal={proposal} />
          </div>
        )}
      </div>
    );
  }
  return (
    <section
      className="flex flex-col gap-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-3"
      aria-label={title}
      data-testid="identity-proposal"
      data-owner
      data-stale={proposal.stale || undefined}
    >
      <div className="flex flex-col">
        <h4 className="text-sm font-medium">{title}</h4>
        <span className="text-xs text-muted-foreground">
          {by}
          {when === "now" ? "just now" : `${when} ago`}
        </span>
      </div>
      <ProposalBody proposal={proposal} />
      {proposal.stale && (
        <p className="text-xs text-muted-foreground" data-testid="identity-proposal-stale">
          {proposal.current_instructions === null
            ? "That role was removed, so this can only be dismissed."
            : "The text changed since this was proposed, so it can't be approved. Dismiss it and ask for a new proposal."}
        </p>
      )}
      {resolve.isError && (
        <p role="alert" className="text-xs text-destructive">
          {resolve.error.message}
        </p>
      )}
      {blockedReason && !proposal.stale && (
        <p className="text-xs text-muted-foreground" data-testid="identity-proposal-blocked">
          {blockedReason}
        </p>
      )}
      <p className="text-xs text-muted-foreground">
        Approving replaces the whole text. {applyTiming(proposal)}
      </p>
      <div className="flex items-center justify-end gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={resolve.isPending}
          data-testid="identity-proposal-dismiss"
          onClick={() => resolve.mutate(false)}
        >
          Dismiss
        </Button>
        <Button
          type="button"
          size="sm"
          disabled={resolve.isPending || proposal.stale || blockedReason !== undefined}
          loading={resolve.isPending && resolve.variables === true}
          data-testid="identity-proposal-approve"
          onClick={() => resolve.mutate(true)}
        >
          Approve
        </Button>
      </div>
    </section>
  );
}

/**
 * The pending proposals for one role (or the Lead), or the ones a ticket asked for.
 * Renders nothing, with no wrapper, when none match.
 */
export function IdentityProposalCards({
  projectId,
  ticketId,
  identityId,
  onAccepted,
  blockedReason,
}: {
  projectId: string | null;
  ticketId?: string;
  identityId?: string;
  /** Called with a proposal the owner just approved, e.g. to refresh an open editor. */
  onAccepted?: (proposal: IdentityProposal) => void;
  /** Why Approve is unavailable for now, e.g. unsaved edits in the open editor. */
  blockedReason?: string;
}) {
  const proposals = useIdentityProposals(projectId).data ?? [];
  const owner = useIsProjectOwner(projectId);
  const shown = proposals.filter(
    (proposal) =>
      (ticketId === undefined || proposal.ticket_id === ticketId) &&
      (identityId === undefined || proposal.identity_id === identityId),
  );
  if (projectId === null || shown.length === 0) return null;
  return (
    <div className="flex flex-col gap-2" data-testid="identity-proposals">
      {shown.map((proposal) => (
        <IdentityProposalCard
          key={proposal.id}
          projectId={projectId}
          proposal={proposal}
          owner={owner}
          onAccepted={onAccepted}
          blockedReason={blockedReason}
        />
      ))}
    </div>
  );
}
