// A mandate proposal a Factory role pointed to in its reply, as a card the owner or a Manager
// can review, edit and accept or dismiss in place. Everyone else reads it. The card loads
// the proposal from the session's own project by id; it never trusts text in the reply.

import { type ReactNode, useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, ScrollTextIcon } from "lucide-react";
import { FenceCardContext } from "@/components/ai-elements/message";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Textarea } from "@/components/ui/textarea";
import {
  acceptMandateProposal,
  dismissMandateProposal,
  factoryKeys,
  getMandateProposalState,
  listMandateProposals,
  writeErrorMessage,
  type MandateProposal,
  type MandateProposalState,
  type MandateProposalStatus,
} from "@/lib/factoryApi";
import { countHiddenCharacters } from "@/lib/hiddenCharacters";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { TextLineDiff } from "@/projectHome/TextLineDiff";
import { MANDATE_PREVIEW_CLASS, mandateTooLarge, sameMandate } from "@/projectHome/mandateText";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";
import { useFenceCardProject } from "./useFenceCardProject";

interface ProposalsPage {
  items: MandateProposal[];
  next_cursor: string | null;
}

/**
 * Where the card's proposal stands. `replaced` is pending with a newer pending proposal;
 * `gone` left the pending list while shown, with no record of how.
 */
type CardState = MandateProposalState | "replaced" | "gone";

const STATUS_LABEL: Record<CardState, string> = {
  pending: "Waiting for review",
  replaced: "Replaced by a newer proposal",
  accepted: "Accepted",
  edited: "Accepted with edits",
  dismissed: "Dismissed",
  gone: "No longer waiting",
};

export function MandateProposalCard({
  proposalId,
  fallback,
}: {
  proposalId: string;
  /** The block as code, shown when the proposal can't be found in the session's project. */
  fallback: ReactNode;
}) {
  const { projectId, settings, sessionLoading } = useFenceCardProject();
  const known = settings.data?.enabled === true && settings.data.beta_available === true;
  const tracked = known && projectId !== null ? projectId : null;
  const proposals = useQuery({
    // The ⋯ menu's count reads the same list, so the card and the count agree.
    queryKey: factoryKeys.mandateProposals(tracked ?? ""),
    queryFn: () => listMandateProposals(tracked!),
    enabled: tracked !== null,
    staleTime: 30_000,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const listed = proposals.data?.items.find((item) => item.id === proposalId);
  const status = useQuery({
    queryKey: factoryKeys.mandateProposalState(tracked ?? "", proposalId),
    queryFn: () => getMandateProposalState(tracked!, proposalId),
    // Only a proposal that has left the pending list needs its own read.
    enabled: tracked !== null && proposals.isSuccess && listed === undefined,
    // A resolution never changes; a stale list can still find it pending.
    staleTime: (query) => (query.state.data?.state === "pending" ? 0 : Infinity),
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const client = useQueryClient();
  // Read before the list caught up with a new proposal: read the list again.
  const pendingButUnlisted = status.data?.state === "pending" && listed === undefined;
  useEffect(() => {
    if (pendingButUnlisted && tracked !== null)
      void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
  }, [client, pendingButUnlisted, tracked]);

  // A proposal shown waiting that then leaves with no outcome on record, such as one
  // another server resolved mid-rollout, says so rather than turning back into code.
  const [seen, setSeen] = useState(false);
  if (listed !== undefined && !seen) setSeen(true);
  const missing = status.error instanceof ApiError && status.error.status === 404;

  let cardState: CardState | null = null;
  let text: string | null = null;
  if (listed !== undefined) {
    const newer = proposals.data!.items.some(
      (item) => item.id !== listed.id && item.updated_at > listed.updated_at,
    );
    cardState = newer ? "replaced" : "pending";
    text = listed.text;
  } else if (status.data !== undefined) {
    cardState = status.data.state;
    text = status.data.text;
  } else if (missing && seen) {
    cardState = "gone";
  }

  const canAccept = known && (settings.data?.permission_level ?? 0) >= LEVEL_MANAGE;
  const open = cardState === "pending" || cardState === "replaced";
  const current = settings.data?.mandate ?? null;
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [editDropped, setEditDropped] = useState(false);

  const settle = (next: MandateProposalState, proposed: string) => {
    if (tracked === null) return;
    client.setQueryData<MandateProposalStatus>(
      factoryKeys.mandateProposalState(tracked, proposalId),
      { id: proposalId, state: next, text: proposed },
    );
    client.setQueryData<ProposalsPage>(
      factoryKeys.mandateProposals(tracked),
      (page) => page && { ...page, items: page.items.filter((item) => item.id !== proposalId) },
    );
    if (next !== "dismissed")
      void client.invalidateQueries({ queryKey: factoryKeys.settings(tracked) });
  };
  const resolve = useMutation({
    mutationFn: async (action: { accept: boolean; edited?: string }) => {
      if (!action.accept) {
        await dismissMandateProposal(tracked!, proposalId);
        return "dismissed" as const;
      }
      const result = await acceptMandateProposal(tracked!, proposalId, action.edited);
      // Only the server's word counts: one without edited accepts saves the proposal as is.
      return result.edited === true ? ("edited" as const) : ("accepted" as const);
    },
    onSuccess: (outcome, action) => {
      setEditing(false);
      setEditDropped(
        outcome === "accepted" && action.edited !== undefined && action.edited !== text,
      );
      settle(outcome, text ?? "");
    },
    // Someone may have resolved it elsewhere meanwhile; the list and its state say how.
    onError: () => {
      if (tracked === null) return;
      void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
      void client.invalidateQueries({
        queryKey: factoryKeys.mandateProposalState(tracked, proposalId),
      });
    },
  });

  // Nothing to show here: another session, another project, Factory off or an unknown id.
  const loading =
    sessionLoading ||
    (projectId !== null && settings.isPending) ||
    (tracked !== null && (proposals.isPending || (listed === undefined && status.isPending)));
  if (cardState === null && !loading) return fallback;

  // Once resolved, the proposed text folds away: an edited accept saved something else.
  const settled = cardState !== null && !open;
  const hidden = countHiddenCharacters(editing ? draft : (text ?? ""));
  const tooLarge = mandateTooLarge(draft);
  return (
    <section
      aria-label="Mandate proposal"
      data-testid="mandate-proposal-card"
      data-state={cardState ?? "loading"}
      className={cn(
        "not-prose my-1 flex flex-col gap-2 rounded-md border border-border bg-muted/30 px-3 py-2",
        TOOL_SURFACE_WIDTH_CLASS,
      )}
    >
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-sm">
        <ScrollTextIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
        <span className="font-medium">Mandate proposal</span>
        <span className="text-muted-foreground">
          · {cardState === null ? "Loading…" : STATUS_LABEL[cardState]}
        </span>
      </div>
      {open && !canAccept && (
        <p className="text-sm text-muted-foreground">
          A Manager or the project owner can accept it.
        </p>
      )}
      {cardState === "edited" && (
        <p className="text-sm text-muted-foreground">
          The saved mandate differs from this proposal. Edit mandate in the project’s ⋯ menu shows
          it.
        </p>
      )}
      {hidden > 0 && !settled && (
        <p className="text-sm text-amber-700 dark:text-amber-400">
          Contains {hidden.toLocaleString()} hidden {hidden === 1 ? "character" : "characters"},
          which agents read even though {hidden === 1 ? "it doesn’t" : "they don’t"} display.
        </p>
      )}
      {editing ? (
        <Textarea
          aria-label="Edited mandate"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          aria-invalid={tooLarge || undefined}
          readOnly={resolve.isPending}
          className="min-h-48 max-h-[55dvh] font-mono text-sm"
        />
      ) : text === null ? null : settled ? (
        <Collapsible className="group/proposed flex flex-col gap-1.5">
          <CollapsibleTrigger className="flex w-fit cursor-pointer items-center gap-1 rounded text-sm text-muted-foreground hover:text-foreground">
            <ChevronRightIcon className="size-3 transition-transform group-data-[state=open]/proposed:rotate-90" />
            Proposed text
          </CollapsibleTrigger>
          <CollapsibleContent>
            <ProposedText text={text} />
          </CollapsibleContent>
        </Collapsible>
      ) : (
        <ProposedText text={text} />
      )}
      {/* A first mandate has nothing to compare with. */}
      {open && text !== null && current !== null && current.trim() !== "" && !editing && (
        <Collapsible className="group/diff flex flex-col gap-1.5">
          <CollapsibleTrigger className="flex w-fit cursor-pointer items-center gap-1 rounded text-sm text-muted-foreground hover:text-foreground">
            <ChevronRightIcon className="size-3 transition-transform group-data-[state=open]/diff:rotate-90" />
            What changed
          </CollapsibleTrigger>
          <CollapsibleContent>
            {sameMandate(text, current) ? (
              <p className="text-sm text-muted-foreground">Same as the current mandate.</p>
            ) : (
              <TextLineDiff before={current} after={text} testId="mandate-proposal-card-diff" />
            )}
          </CollapsibleContent>
        </Collapsible>
      )}
      {editing && tooLarge && (
        <p className="text-sm text-destructive">Too long for a mandate. Shorten it to save.</p>
      )}
      {editDropped && (
        <p role="alert" className="text-sm text-destructive">
          The server saved the proposal without your edits. Open Edit mandate to apply them.
        </p>
      )}
      {resolve.isError && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(resolve.error)}
        </p>
      )}
      {open && canAccept && (
        <div className="flex flex-wrap justify-end gap-1">
          {editing ? (
            <>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                disabled={resolve.isPending}
                onClick={() => setEditing(false)}
              >
                Cancel
              </Button>
              <Button
                type="button"
                size="sm"
                loading={resolve.isPending}
                disabled={tooLarge}
                onClick={() => resolve.mutate({ accept: true, edited: draft })}
              >
                Save as mandate
              </Button>
            </>
          ) : (
            <>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                disabled={resolve.isPending}
                onClick={() => resolve.mutate({ accept: false })}
              >
                Dismiss
              </Button>
              {cardState === "pending" && (
                <>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={resolve.isPending}
                    onClick={() => {
                      setDraft(text ?? "");
                      setEditing(true);
                    }}
                  >
                    Edit
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    loading={resolve.isPending}
                    onClick={() => resolve.mutate({ accept: true })}
                  >
                    Accept
                  </Button>
                </>
              )}
            </>
          )}
        </div>
      )}
    </section>
  );
}

/** The proposed mandate, rendered. Its own fenced blocks stay code, never cards. */
function ProposedText({ text }: { text: string }) {
  return (
    <div
      role="region"
      aria-label="Proposed mandate"
      className="max-h-80 overflow-y-auto rounded-md border border-border bg-background px-3 py-2"
    >
      {text.trim() ? (
        <FenceCardContext.Provider value={null}>
          <FilePathAwareMessageResponse
            mode="static"
            breaks
            literalHtml
            className={MANDATE_PREVIEW_CLASS}
          >
            {text}
          </FilePathAwareMessageResponse>
        </FenceCardContext.Provider>
      ) : (
        <p className="text-sm text-muted-foreground">An empty mandate.</p>
      )}
    </div>
  );
}
