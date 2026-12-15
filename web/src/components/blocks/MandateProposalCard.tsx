// A Factory role's `mandate_propose` call, as a card the owner or a Manager can review, edit and
// accept or dismiss in place. Everyone else reads it.

import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, ScrollTextIcon } from "lucide-react";
import { Shimmer } from "@/components/ai-elements/shimmer";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Textarea } from "@/components/ui/textarea";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { useSession } from "@/hooks/useSession";
import {
  acceptMandateProposal,
  dismissMandateProposal,
  factoryKeys,
  getMandateProposalState,
  listMandateProposals,
  writeErrorMessage,
  type MandateProposal,
  type MandateProposalState,
} from "@/lib/factoryApi";
import { countHiddenCharacters } from "@/lib/hiddenCharacters";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import type { ToolState } from "@/lib/renderItems";
import { parseToolOutput } from "@/lib/toolValue";
import { cn } from "@/lib/utils";
import { TextLineDiff } from "@/projectHome/TextLineDiff";
import { MANDATE_PREVIEW_CLASS, mandateTooLarge, sameMandate } from "@/projectHome/mandateText";
import { readFactorySettings, useFactoryFeature } from "@/projectHome/useFactoryProject";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";

// The Factory tool as each harness names it: bare, under its service, and behind `mcp__omnigent__`.
const MANDATE_PROPOSE_TOOL = /^(?:mcp__)?(?:omnigent__)?(?:_?omnigent_factory__)?mandate_propose$/;

/** Whether a tool call is a Factory role proposing a new project mandate. */
export function isMandateProposeTool(name: string): boolean {
  return MANDATE_PROPOSE_TOOL.test(name);
}

/** The proposal's id, from the tool's "Proposal <id> (data for review)" result. */
export function mandateProposalId(output: string | null): string | null {
  if (output === null) return null;
  return (
    /\bProposal ([\w-]{1,64}) \(data for review\)/.exec(parseToolOutput(output).text)?.[1] ?? null
  );
}

interface ProposalsPage {
  items: MandateProposal[];
  next_cursor: string | null;
}
/** Where the card's proposal stands; `replaced` is pending with a newer pending proposal. */
type CardState = MandateProposalState | "replaced";

const STATUS_LABEL: Record<CardState, string> = {
  pending: "Waiting for review",
  replaced: "Replaced by a newer proposal",
  accepted: "Accepted",
  edited: "Accepted with edits",
  dismissed: "Dismissed",
  unknown: "No longer pending",
};

/** The Factory project of a role's session, with the viewer's read of its settings. */
function useSessionProject(sessionId: string | null) {
  const featureOn = useFactoryFeature();
  const { session } = useSession(featureOn ? sessionId : null);
  const projectId =
    featureOn && session?.labels?.["omnigent.project_identity_id"]
      ? (session.projectId ?? null)
      : null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled: Boolean(projectId),
    staleTime: 30_000,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  return { projectId, settings };
}

export function MandateProposalCard({
  arguments: args,
  output,
  state,
}: {
  arguments: Record<string, unknown>;
  output: string | null;
  state: ToolState;
}) {
  const text = typeof args.text === "string" ? args.text : "";
  const proposalId = mandateProposalId(output);
  const { projectId, settings } = useSessionProject(useScopedConversationId());
  const known = settings.data?.enabled === true && settings.data.beta_available === true;
  const tracked = known && projectId !== null && proposalId !== null ? projectId : null;
  const proposals = useQuery({
    // The ⋯ menu's count reads the same list, so the card and the count agree.
    queryKey: factoryKeys.mandateProposals(tracked ?? ""),
    queryFn: () => listMandateProposals(tracked!),
    enabled: tracked !== null,
    staleTime: 30_000,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const listed = proposals.data?.items.find((item) => item.id === proposalId);
  const resolved = useQuery({
    queryKey: factoryKeys.mandateProposalState(tracked ?? "", proposalId ?? ""),
    queryFn: () => getMandateProposalState(tracked!, proposalId!),
    // Only a proposal that has left the pending list needs its own read.
    enabled: tracked !== null && proposals.isSuccess && listed === undefined,
    // A resolution never changes; a stale list can still find it pending.
    staleTime: (query) => (query.state.data?.state === "pending" ? 0 : Infinity),
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const client = useQueryClient();
  // Read before the list caught up with a new proposal: read the list again.
  const pendingButUnlisted = resolved.data?.state === "pending" && listed === undefined;
  useEffect(() => {
    if (pendingButUnlisted && tracked !== null)
      void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
  }, [client, pendingButUnlisted, tracked]);

  let cardState: CardState | null = null;
  if (listed !== undefined) {
    const newer = proposals.data!.items.some(
      (item) => item.id !== listed.id && item.updated_at > listed.updated_at,
    );
    cardState = newer ? "replaced" : "pending";
  } else if (resolved.data !== undefined) cardState = resolved.data.state;

  const canAccept = known && (settings.data?.permission_level ?? 0) >= LEVEL_MANAGE;
  const open = cardState === "pending" || cardState === "replaced";
  const current = settings.data?.mandate ?? null;
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(text);

  const settle = (next: MandateProposalState) => {
    if (tracked === null || proposalId === null) return;
    client.setQueryData(factoryKeys.mandateProposalState(tracked, proposalId), {
      id: proposalId,
      state: next,
    });
    client.setQueryData<ProposalsPage>(
      factoryKeys.mandateProposals(tracked),
      (page) => page && { ...page, items: page.items.filter((item) => item.id !== proposalId) },
    );
    if (next !== "dismissed")
      void client.invalidateQueries({ queryKey: factoryKeys.settings(tracked) });
  };
  const [editDropped, setEditDropped] = useState(false);
  const resolve = useMutation({
    mutationFn: async (action: { accept: boolean; edited?: string }) => {
      if (!action.accept) {
        await dismissMandateProposal(tracked!, proposalId!);
        return "dismissed" as const;
      }
      const result = await acceptMandateProposal(tracked!, proposalId!, action.edited);
      // Only the server's word counts: one without edited accepts saves the proposal as is.
      return result.edited === true ? ("edited" as const) : ("accepted" as const);
    },
    onSuccess: (outcome, action) => {
      setEditing(false);
      setEditDropped(
        outcome === "accepted" && action.edited !== undefined && action.edited !== text,
      );
      settle(outcome);
    },
    // Someone may have resolved it elsewhere meanwhile; the list and its state say how.
    onError: () => {
      if (tracked === null || proposalId === null) return;
      void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
      void client.invalidateQueries({
        queryKey: factoryKeys.mandateProposalState(tracked, proposalId),
      });
    },
  });

  const proposing = state === "input-available";
  const hidden = countHiddenCharacters(text);
  const tooLarge = mandateTooLarge(draft);
  return (
    <section
      aria-label="Mandate proposal"
      data-testid="mandate-proposal-card"
      data-state={proposing ? "proposing" : (cardState ?? "loading")}
      className={cn(
        "not-prose my-1 flex flex-col gap-2 rounded-md border border-border bg-muted/30 px-3 py-2",
        TOOL_SURFACE_WIDTH_CLASS,
      )}
    >
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-sm">
        <ScrollTextIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
        <span className="font-medium">Mandate proposal</span>
        {proposing ? (
          <Shimmer as="span" className="text-sm">
            Proposing…
          </Shimmer>
        ) : (
          cardState !== null && (
            <span className="text-muted-foreground">· {STATUS_LABEL[cardState]}</span>
          )
        )}
      </div>
      {cardState === "replaced" && (
        <p className="text-sm text-muted-foreground">A newer proposal below replaces this one.</p>
      )}
      {open && !canAccept && (
        <p className="text-sm text-muted-foreground">
          A Manager or the project owner can accept it.
        </p>
      )}
      {hidden > 0 && (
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
      ) : (
        <div
          role="region"
          aria-label="Proposed mandate"
          className="max-h-80 overflow-y-auto rounded-md border border-border bg-background px-3 py-2"
        >
          {text.trim() ? (
            <FilePathAwareMessageResponse
              mode="static"
              breaks
              literalHtml
              className={MANDATE_PREVIEW_CLASS}
            >
              {text}
            </FilePathAwareMessageResponse>
          ) : (
            <p className="text-sm text-muted-foreground">An empty mandate.</p>
          )}
        </div>
      )}
      {open && current !== null && !editing && (
        <Collapsible className="group flex flex-col gap-1.5">
          <CollapsibleTrigger className="flex w-fit cursor-pointer items-center gap-1 rounded text-sm text-muted-foreground hover:text-foreground">
            <ChevronRightIcon className="size-3 transition-transform group-data-[state=open]:rotate-90" />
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
                onClick={() => {
                  setEditing(false);
                  setDraft(text);
                }}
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
                      setDraft(text);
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
