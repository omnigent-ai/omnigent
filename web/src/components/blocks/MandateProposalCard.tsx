// A mandate proposal a Factory role pointed to in its reply, as a card the owner or a Manager
// can review, edit and accept or dismiss in place. Everyone else reads it. The card loads
// the proposal from the session's own project by id; it never trusts text in the reply.

import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useState,
  useSyncExternalStore,
} from "react";
import {
  type MutationState,
  queryOptions,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { CheckIcon, ChevronRightIcon, CopyIcon, ScrollTextIcon } from "lucide-react";
import { FenceCardContext } from "@/components/ai-elements/message";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Textarea } from "@/components/ui/textarea";
import {
  acceptEditedMandateProposal,
  acceptMandateProposal,
  dismissMandateProposal,
  factoryFilesUnsupported,
  factoryKeys,
  getMandateProposalState,
  listMandateProposals,
  writeErrorMessage,
  type MandateProposalsPage,
  type MandateProposalState,
  type MandateProposalStatus,
} from "@/lib/factoryApi";
import { copyText } from "@/lib/clipboard";
import { FactoryReplyItemContext } from "@/lib/factoryQuestionAnswer";
import { partitionProposals } from "@/lib/mandateProposals";
import { countHiddenCharacters } from "@/lib/hiddenCharacters";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { teamAccess } from "@/projectHome/FactoryTeamDialog";
import { projectHomePath } from "@/projectHome/projectHomeNavigation";
import { useCopyFeedback } from "@/pullRequestCommitHistory/useCopyFeedback";
import { TextLineDiff } from "@/projectHome/TextLineDiff";
import { MANDATE_PREVIEW_CLASS, mandateTooLarge, sameMandate } from "@/projectHome/mandateText";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";
import { useFenceCardProject } from "./useFenceCardProject";

/**
 * Where the card's proposal stands. `gone` left the pending list while shown, with no record
 * of how.
 */
type CardState = MandateProposalState | "gone";

const STATUS_LABEL: Record<CardState, string> = {
  pending: "Waiting for review",
  replaced: "Replaced by a newer proposal",
  accepted: "Accepted",
  edited: "Accepted with edits",
  dismissed: "Dismissed",
  gone: "No longer waiting",
};

/** What a card asks of its proposal: accept it, as proposed or with an edit, or dismiss it. */
interface ResolveAction {
  accept: boolean;
  edited?: string;
}

/** What a proposal's card leaves for one that mounts in its place. */
export interface ProposalCardMemory {
  /** The open edit's draft, or one closed unsaved, for a later card to offer; unset otherwise. */
  draft?: string;
  /** The reply whose card has the proposal's one open edit; only it, or the pin, takes *draft*. */
  place?: string | null;
  /** The text it last showed waiting, for when it leaves the list with no outcome on record. */
  seenText?: string;
}

/**
 * A chat's proposal cards, by proposal id. A card moving between a reply and the chat's pinned
 * cards mounts anew and picks up what it had here; without a chat, each card keeps its own.
 * A proposal's cards hear when its open edit moves to another copy.
 */
export class ProposalCardMemories {
  private readonly entries = new Map<string, ProposalCardMemory>();
  private readonly listeners = new Set<() => void>();

  get(proposalId: string): ProposalCardMemory | undefined {
    return this.entries.get(proposalId);
  }

  set(proposalId: string, entry: ProposalCardMemory): void {
    const moved = this.entries.get(proposalId)?.place !== entry.place;
    this.entries.set(proposalId, entry);
    if (moved) for (const listener of this.listeners) listener();
  }

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => void this.listeners.delete(listener);
  };
}

export const ProposalCardMemoryContext = createContext<ProposalCardMemories | null>(null);

const hearNothing = () => () => {};

/** *projectId*'s waiting proposals, as every chat card and pin reads them; `null` reads none. */
export function mandateProposalsQuery(projectId: string | null) {
  return queryOptions({
    // The ⋯ menu's count reads the same list, so the card and the count agree.
    queryKey: factoryKeys.mandateProposals(projectId ?? ""),
    queryFn: () => listMandateProposals(projectId!),
    enabled: projectId !== null,
    staleTime: 30_000,
    // Away from the project page nothing else re-reads it, so coming back to the chat does:
    // another viewer's outcome or a newer proposal shows without a reload.
    refetchOnWindowFocus: true,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
}

export function MandateProposalCard({
  proposalId,
  fallback,
  pinnedFrom,
}: {
  proposalId: string;
  /** The block as code, shown when the proposal can't be found in the session's project. */
  fallback: ReactNode;
  /** For the chat's pinned card: the reply it was pinned from. */
  pinnedFrom?: string;
}) {
  const {
    projectId,
    settings,
    projectName,
    owner,
    loading: projectLoading,
  } = useFenceCardProject();
  const known = settings.data?.enabled === true && settings.data.beta_available === true;
  const tracked = known && projectId !== null ? projectId : null;
  const proposals = useQuery(mandateProposalsQuery(tracked));
  const listed = proposals.data?.items.find((item) => item.id === proposalId);
  // An older server still lists one its session replaced; the list sets it apart.
  const listedReplaced = proposals.data?.replaced?.find((item) => item.id === proposalId);
  const unlisted = listed === undefined && listedReplaced === undefined;
  const status = useQuery({
    queryKey: factoryKeys.mandateProposalState(tracked ?? "", proposalId),
    queryFn: () => getMandateProposalState(tracked!, proposalId),
    // Only a proposal that has left the pending list needs its own read.
    enabled: tracked !== null && proposals.isSuccess && unlisted,
    // A resolution never changes; a stale list can still find it pending.
    staleTime: (query) => (query.state.data?.state === "pending" ? 0 : Infinity),
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  const client = useQueryClient();
  // Read before the list caught up with a new proposal: read the list again. One still stored
  // after it was replaced reads pending, and says so.
  const pendingButUnlisted =
    status.data?.state === "pending" && status.data.replaced !== true && unlisted;
  useEffect(() => {
    if (pendingButUnlisted && tracked !== null)
      void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
  }, [client, pendingButUnlisted, tracked]);

  const memory = useContext(ProposalCardMemoryContext);
  const replyItemId = useContext(FactoryReplyItemContext);
  const place = pinnedFrom ?? replyItemId;
  const remember = (update: ProposalCardMemory) =>
    memory?.set(proposalId, { ...memory.get(proposalId), ...update });
  // A proposal shown waiting that then leaves with no outcome on record, such as one
  // another server resolved mid-rollout, says so rather than turning back into code.
  const [seenText, setSeenText] = useState(() => memory?.get(proposalId)?.seenText ?? null);
  const shown =
    listed ?? listedReplaced ?? (status.data?.state === "pending" ? status.data : undefined);
  if (shown !== undefined && seenText !== shown.text) setSeenText(shown.text);
  useEffect(() => {
    if (seenText !== null) memory?.set(proposalId, { ...memory.get(proposalId), seenText });
  }, [memory, proposalId, seenText]);
  const missing = status.error instanceof ApiError && status.error.status === 404;

  let cardState: CardState | null = null;
  let text: string | null = null;
  // A resolution is final, so it outranks a list read that started before it.
  const resolution = status.data?.state === "pending" ? undefined : status.data;
  if (resolution !== undefined) {
    cardState = resolution.state;
    text = resolution.text;
  } else if (listed !== undefined) {
    cardState = "pending";
    text = listed.text;
  } else if (listedReplaced !== undefined) {
    cardState = "replaced";
    text = listedReplaced.text;
  } else if (status.data !== undefined) {
    // One still stored after it was replaced reads pending and says so; unmarked, it can wait
    // again once the newer one is resolved, so it isn't cached as resolved.
    cardState = status.data.replaced === true ? "replaced" : status.data.state;
    text = status.data.text;
  } else if (missing && seenText !== null) {
    cardState = "gone";
    text = seenText;
  }

  const canAccept = known && teamAccess(owner, settings.data?.permission_level ?? 0).canManage;
  const open = cardState === "pending";
  const current = settings.data?.mandate ?? null;
  // The pinned card is the chat's one live copy, so it takes up an edit from any reply's copy.
  const remembered = memory?.get(proposalId);
  const kept =
    pinnedFrom !== undefined || remembered?.place === place ? remembered?.draft : undefined;
  const [editingOpen, setEditingOpen] = useState(kept !== undefined);
  // Only a waiting proposal takes an edit: one replaced or resolved mid-edit closes it.
  const editing = editingOpen && cardState === "pending";
  const [draft, setDraftText] = useState(kept ?? "");
  // An edit closed that way keeps its draft to copy, so nothing typed is lost.
  const [lostDraft, setLostDraft] = useState<{ text: string; replaced: boolean } | null>(null);
  const draftCopy = useCopyFeedback();
  // Each change is kept for a card that mounts in this one's place.
  const setDraft = (next: string) => {
    remember({ draft: next, place });
    setDraftText(next);
  };
  // A proposal has one open edit: Edit on another copy takes it there, text and all, so this
  // copy's editor closes with nothing lost.
  const editPlace = useSyncExternalStore(
    memory?.subscribe ?? hearNothing,
    () => memory?.get(proposalId)?.place,
  );
  if (memory !== null && pinnedFrom === undefined && editingOpen && editPlace !== place)
    setEditingOpen(false);
  const openEdit = () => {
    setDraft(memory?.get(proposalId)?.draft ?? text ?? "");
    setEditingOpen(true);
  };
  // The pin takes over the edit, so only its reply's copy offers it once the pin goes.
  useEffect(() => {
    const entry = memory?.get(proposalId);
    if (pinnedFrom !== undefined && editingOpen && entry?.draft !== undefined)
      memory?.set(proposalId, { ...entry, place });
  }, [memory, proposalId, editingOpen, place, pinnedFrom]);
  const closeEdit = () => {
    remember({ draft: undefined });
    setEditingOpen(false);
  };

  const settle = async (next: MandateProposalState, proposed: string) => {
    if (tracked === null) return;
    // A list or state read that started before the resolution would put the proposal back.
    await client.cancelQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
    await client.cancelQueries({
      queryKey: factoryKeys.mandateProposalState(tracked, proposalId),
    });
    client.setQueryData<MandateProposalStatus>(
      factoryKeys.mandateProposalState(tracked, proposalId),
      { id: proposalId, state: next, text: proposed },
    );
    client.setQueryData<MandateProposalsPage>(factoryKeys.mandateProposals(tracked), (page) => {
      if (!page) return page;
      // An older server's earlier proposal set apart as replaced by this one waits again.
      const rest = [...page.items, ...(page.replaced ?? [])].filter(
        (item) => item.id !== proposalId,
      );
      const { waiting, replaced } = partitionProposals(rest);
      return { ...page, items: waiting, replaced };
    });
    if (next !== "dismissed")
      void client.invalidateQueries({ queryKey: factoryKeys.settings(tracked) });
  };
  // Keyed to the proposal, so a card mounted in place of the one that sent it stays busy, shows
  // its error and knows its own save.
  const resolveKey = ["factory", tracked ?? "", "mandate-proposal-resolve", proposalId];
  const lastResolve = useMutationState({
    filters: { mutationKey: resolveKey, exact: true },
    select: (mutation) => mutation.state as MutationState<unknown, Error, ResolveAction>,
  }).at(-1);
  const resolving = lastResolve?.status === "pending";
  const resolve = useMutation({
    mutationKey: resolveKey,
    mutationFn: async (action: ResolveAction) => {
      if (!action.accept) {
        await dismissMandateProposal(tracked!, proposalId);
        return "dismissed" as const;
      }
      if (action.edited === undefined) {
        await acceptMandateProposal(tracked!, proposalId);
        return "accepted" as const;
      }
      const result = await acceptEditedMandateProposal(tracked!, proposalId, action.edited);
      return result.edited ? ("edited" as const) : ("accepted" as const);
    },
    onSuccess: async (outcome, action) => {
      setEditingOpen(false);
      // Only the draft this save sent is forgotten; another copy's open edit keeps its own.
      if (action.edited !== undefined && memory?.get(proposalId)?.draft === action.edited)
        remember({ draft: undefined });
      await settle(outcome, text ?? "");
    },
    // Someone may have resolved it elsewhere meanwhile; the list and its state say how.
    onError: (error) => {
      // A server without edited accepts changed nothing; keep the draft.
      if (tracked === null || factoryFilesUnsupported(error)) return;
      void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(tracked) });
      void client.invalidateQueries({
        queryKey: factoryKeys.mandateProposalState(tracked, proposalId),
      });
    },
  });

  // Not while its accept is in flight: a list read landing then already lacks the proposal,
  // which the server removes once the edit saves. A draft this page's save sent just closes;
  // any other stays remembered, so a card mounted in this one's place offers it too.
  if (editingOpen && !resolving && cardState !== null && cardState !== "pending") {
    if (lastResolve?.status === "success" && lastResolve.variables?.edited === draft) closeEdit();
    else {
      setEditingOpen(false);
      setLostDraft({ text: draft, replaced: cardState === "replaced" });
    }
  }

  // Nothing to show here: another session, another project, Factory off or an unknown id.
  // A read counts only while a request is out (`isLoading`): a disabled one, one a failed
  // list never enables, or one paused while the browser is offline leaves the block as code.
  const loading =
    projectLoading || (tracked !== null && (proposals.isLoading || (unlisted && status.isLoading)));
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
          The saved mandate differs from this proposal.{" "}
          {projectName !== null ? (
            <>
              <Link
                to={projectHomePath(projectName, projectId ?? undefined)}
                className="text-foreground underline-offset-2 hover:underline"
              >
                {projectName}
              </Link>
              ’s Edit mandate, in its ⋯ menu, shows it.
            </>
          ) : (
            "The project’s Edit mandate, in its ⋯ menu, shows it."
          )}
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
          readOnly={resolving}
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
      {lostDraft !== null && (
        <div role="status" className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
          <span className="text-muted-foreground">
            {lostDraft.replaced
              ? "A newer proposal replaced this one while you were editing. Your edits weren’t saved."
              : "This proposal was resolved elsewhere while you were editing. Your edits weren’t saved."}
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => draftCopy.copy(() => copyText(lostDraft.text))}
          >
            {draftCopy.stateOf() === "copied" ? (
              <CheckIcon aria-hidden />
            ) : (
              <CopyIcon aria-hidden />
            )}
            {draftCopy.stateOf() === "copied"
              ? "Copied"
              : draftCopy.stateOf() === "failed"
                ? "Couldn’t copy"
                : "Copy your edits"}
          </Button>
        </div>
      )}
      {editing && tooLarge && (
        <p className="text-sm text-destructive">Too long for a mandate. Shorten it to save.</p>
      )}
      {lastResolve?.status === "error" && (
        <p role="alert" className="text-sm text-destructive">
          {factoryFilesUnsupported(lastResolve.error)
            ? "This server can’t save an edited proposal yet. Accept it as written, or change the mandate in Edit mandate."
            : writeErrorMessage(lastResolve.error)}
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
                disabled={resolving}
                onClick={closeEdit}
              >
                Cancel
              </Button>
              <Button
                type="button"
                size="sm"
                loading={resolving}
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
                disabled={resolving}
                onClick={() => resolve.mutate({ accept: false })}
              >
                Dismiss
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={resolving}
                onClick={openEdit}
              >
                Edit
              </Button>
              <Button
                type="button"
                size="sm"
                loading={resolving}
                onClick={() => resolve.mutate({ accept: true })}
              >
                Accept
              </Button>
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
