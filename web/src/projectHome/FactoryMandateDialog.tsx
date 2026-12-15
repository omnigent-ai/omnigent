// A Factory project's mandate in its own dialog: rendered for everyone who can read the
// project, and written by its owner and Managers, who also accept or dismiss agents'
// proposed replacements. The server decides who may save.

import { useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import {
  acceptMandateProposal,
  dismissMandateProposal,
  factoryFilesUnsupported,
  factoryKeys,
  listMandateProposals,
  updateMandate,
  writeErrorMessage,
  type MandateProposal,
} from "@/lib/factoryApi";
import { teamAccess } from "./FactoryTeamDialog";
import { countHiddenCharacters } from "@/lib/hiddenCharacters";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { relativeTime } from "@/lib/relativeTime";
import { TextLineDiff } from "./TextLineDiff";
import { readFactorySettings } from "./useFactoryProject";

/** Most UTF-8 bytes a mandate may hold; mirrors `PROJECT_MANDATE_MAX_BYTES` on the server. */
export const MANDATE_MAX_BYTES = 32_000;
/** Most characters a mandate may take once stored as JSON; mirrors `PROJECT_MANDATE_MAX_STORED`. */
export const MANDATE_MAX_STORED = 40_000;
/** Past this size every session's instructions grow noticeably, so the dialog says so. */
const MANDATE_LARGE_BYTES = 16_000;

const encoder = new TextEncoder();
const SHORT_ESCAPES = new Set(['"', "\\", "\n", "\r", "\t", "\b", "\f"]);

/** The mandate's length as the server stores it: JSON with everything but printable ASCII escaped. */
function storedLength(text: string): number {
  let length = 2;
  for (const character of text) {
    const code = character.codePointAt(0) ?? 0;
    if (SHORT_ESCAPES.has(character)) length += 2;
    else if (code >= 0x20 && code <= 0x7e) length += 1;
    else length += code > 0xffff ? 12 : 6;
  }
  return length;
}

// Document-scale headings for a long mandate: distinct from body text, but sized for a dialog.
const MANDATE_PREVIEW_CLASS =
  "text-sm [&_[data-streamdown=heading-1]]:text-lg [&_[data-streamdown=heading-2]]:text-base [&_[data-streamdown=heading-3]]:text-sm [&_[data-streamdown^=heading]]:mt-5 [&_[data-streamdown^=heading]]:mb-1.5";

/** The mandate as first read, whether the caller may change it, and if proposals exist. */
interface LoadedMandate {
  mandate: string;
  canEdit: boolean;
  /** Proposals are a beta feature; without it the dialog never asks for them. */
  betaAvailable: boolean;
}

interface Resolution {
  proposal: MandateProposal;
  accept: boolean;
}

export function FactoryMandateDialog({
  projectId,
  projectName,
  owner = false,
  onClose,
}: {
  projectId: string;
  projectName: string;
  /** Ownership comes from the caller's own project listing, never their share level. */
  owner?: boolean;
  onClose: () => void;
}) {
  // Start from the server's mandate as it is now, not a cached copy; the last save still wins.
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    staleTime: 0,
  });
  // The first fresh read, kept so a later refresh doesn't change what's being edited.
  const [loaded, setLoaded] = useState<LoadedMandate | null>(null);
  if (loaded === null && settings.isSuccess && settings.isFetchedAfterMount) {
    setLoaded({
      mandate: settings.data.mandate,
      canEdit: teamAccess(owner, settings.data.permission_level).canManage,
      betaAvailable: settings.data.beta_available === true,
    });
  }
  const queryClient = useQueryClient();
  const proposalsKey = factoryKeys.mandateProposals(projectId);
  const proposals = useQuery({
    queryKey: proposalsKey,
    queryFn: () => listMandateProposals(projectId),
    enabled: loaded?.betaAvailable === true,
    staleTime: 0,
    // Like the menu's count, which shares this query: a lasting refusal isn't retried.
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  // Proposals show only with beta on, never from a cache an earlier visit filled, and not at
  // all on a server without their routes, which answers with a generic unmatched route.
  const proposalsShown =
    loaded?.betaAvailable === true &&
    !(proposals.isError && factoryFilesUnsupported(proposals.error));
  const resolve = useMutation({
    mutationFn: async ({ proposal, accept }: Resolution) => {
      if (accept) await acceptMandateProposal(projectId, proposal.id);
      else await dismissMandateProposal(projectId, proposal.id);
    },
    onSuccess: (_result, { proposal, accept }) => {
      queryClient.setQueryData<{ items: MandateProposal[]; next_cursor: string | null }>(
        proposalsKey,
        (page) => page && { ...page, items: page.items.filter((item) => item.id !== proposal.id) },
      );
      // Accepting replaced the mandate, so every view of the settings reads it again.
      if (accept) void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
    },
    onSettled: () => void queryClient.invalidateQueries({ queryKey: proposalsKey }),
  });
  const save = useMutation({
    mutationFn: (mandate: string) => updateMandate(projectId, mandate),
    onSuccess: (next) => {
      queryClient.setQueryData(factoryKeys.settings(projectId), next);
      onClose();
    },
  });
  let content = (
    <div className="flex min-h-48 items-center justify-center">
      <Spinner className="size-5 text-muted-foreground" aria-label="Loading mandate" />
    </div>
  );
  if (loaded !== null) {
    content = (
      <MandateForm
        initial={loaded.mandate}
        canEdit={loaded.canEdit}
        pending={save.isPending}
        error={save.isError ? save.error : null}
        onSave={(mandate) => save.mutate(mandate)}
        onClose={onClose}
        proposals={proposalsShown ? (proposals.data?.items ?? []) : []}
        proposalsFailed={proposalsShown && proposals.isError && !proposals.isFetching}
        onRetryProposals={() => void proposals.refetch()}
        resolving={resolve.isPending}
        resolveError={resolve.isError ? resolve.error : null}
        onResolve={(resolution, onAccepted) =>
          resolve.mutate(resolution, { onSuccess: () => resolution.accept && onAccepted() })
        }
      />
    );
  } else if (settings.isError && !settings.isFetching) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 text-sm">
        <span className="text-muted-foreground">Couldn’t load the mandate.</span>
        <Button variant="outline" size="sm" onClick={() => void settings.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !save.isPending && !resolve.isPending) onClose();
      }}
    >
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Mandate</DialogTitle>
          <DialogDescription>
            Every agent session in <span className="font-medium">{projectName}</span> follows the
            mandate, the Lead included. Running sessions pick up changes when they restart.
          </DialogDescription>
          {loaded !== null && !loaded.canEdit && (
            <p className="text-sm text-muted-foreground" data-testid="factory-mandate-read-only">
              Only a Manager or the project owner changes the mandate.
            </p>
          )}
        </DialogHeader>
        {content}
      </DialogContent>
    </Dialog>
  );
}

function withoutTrailingNewlines(text: string): string {
  return text.replace(/\n+$/, "");
}

/** When an agent proposed it, e.g. "Proposed 5m ago". */
function proposedWhen(proposal: MandateProposal): string {
  const when = relativeTime(proposal.updated_at * 1000);
  if (!when) return "Proposed";
  return when === "now" ? "Proposed just now" : `Proposed ${when} ago`;
}

function MandateForm({
  initial,
  canEdit,
  pending,
  error,
  onSave,
  onClose,
  proposals,
  proposalsFailed,
  onRetryProposals,
  resolving,
  resolveError,
  onResolve,
}: {
  initial: string;
  canEdit: boolean;
  pending: boolean;
  error: unknown;
  onSave: (mandate: string) => void;
  onClose: () => void;
  proposals: MandateProposal[];
  proposalsFailed: boolean;
  onRetryProposals: () => void;
  resolving: boolean;
  resolveError: unknown;
  onResolve: (resolution: Resolution, onAccepted: () => void) => void;
}) {
  // The mandate as the server has it; an accepted proposal becomes the new one.
  const [baseline, setBaseline] = useState(initial);
  const [draft, setDraft] = useState(initial);
  // Proposals listed when another was accepted: each was written against the older mandate.
  const [outdated, setOutdated] = useState<ReadonlySet<string>>(new Set());
  // The list as it stands when an Accept succeeds, which may have refreshed since the click.
  const listed = useRef(proposals);
  listed.current = proposals;
  const [accepted, setAccepted] = useState(false);
  // Editors open on Write, as the app's other Markdown editors do; others read it rendered.
  const [mode, setMode] = useState<"write" | "preview">(canEdit ? "write" : "preview");
  const bytes = encoder.encode(draft).length;
  // Non-ASCII text can fit the byte limit yet escape past the stored one.
  const tooLongToStore = storedLength(draft) > MANDATE_MAX_STORED;
  const tooLarge = bytes > MANDATE_MAX_BYTES || tooLongToStore;
  const large = !tooLarge && bytes > MANDATE_LARGE_BYTES;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (canEdit && !pending && !resolving && !tooLarge && draft !== baseline) onSave(draft);
  }
  const unsavedEdits = draft !== baseline;
  return (
    <form onSubmit={submit} className="flex flex-col gap-2">
      {accepted && !unsavedEdits && (
        <p role="status" className="text-sm text-muted-foreground">
          Accepted. The mandate is updated.
        </p>
      )}
      {proposals.length > 0 && (
        <section aria-label="Proposed changes" className="flex flex-col gap-2">
          <h3 className="text-sm font-medium">Proposed changes</h3>
          <p className="text-sm text-muted-foreground">
            {canEdit
              ? "Agents suggested these. Each replaces the whole mandate, and only once you accept it."
              : "Agents suggested these. Each replaces the whole mandate, and only once a Manager or the project owner accepts it."}
          </p>
          {canEdit && unsavedEdits && (
            <p className="text-sm text-muted-foreground">
              Save or cancel your edits before accepting a replacement.
            </p>
          )}
          {proposals.map((proposal) => {
            const hidden = countHiddenCharacters(proposal.text);
            const stale = outdated.has(proposal.id);
            const unchanged =
              withoutTrailingNewlines(proposal.text) === withoutTrailingNewlines(baseline);
            return (
              <div
                key={proposal.id}
                role="group"
                aria-label="Proposed mandate"
                data-stale={stale || undefined}
                className="flex flex-col gap-2 rounded-lg border border-border p-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-sm font-medium">{proposedWhen(proposal)}</p>
                  {canEdit && (
                    <div className="flex shrink-0 gap-1">
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={pending || resolving}
                        onClick={() => onResolve({ proposal, accept: false }, () => undefined)}
                      >
                        Dismiss
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={pending || resolving || unsavedEdits || stale}
                        onClick={() =>
                          onResolve({ proposal, accept: true }, () => {
                            setBaseline(proposal.text);
                            setDraft(proposal.text);
                            setAccepted(true);
                            setOutdated(
                              (current) =>
                                new Set([
                                  ...current,
                                  ...listed.current
                                    .filter((other) => other.id !== proposal.id)
                                    .map((other) => other.id),
                                ]),
                            );
                          })
                        }
                      >
                        Accept
                      </Button>
                    </div>
                  )}
                </div>
                {stale && (
                  <p className="text-sm text-amber-700 dark:text-amber-400">
                    Proposed before the change you just accepted. Accepting it would undo that
                    change.
                  </p>
                )}
                {hidden > 0 && (
                  <p className="text-sm text-amber-700 dark:text-amber-400">
                    Contains {hidden.toLocaleString()} hidden{" "}
                    {hidden === 1 ? "character" : "characters"}, which agents read even though
                    {hidden === 1 ? " it doesn’t" : " they don’t"} display.
                    {/* Folded unchanged lines, or no diff at all, can hold some of them. */}
                    {!unchanged && " Lines shown below spell them out as ⟨U+…⟩."}
                  </p>
                )}
                {unchanged ? (
                  <p className="text-sm text-muted-foreground">Same as the current mandate.</p>
                ) : (
                  <TextLineDiff
                    before={baseline}
                    after={proposal.text}
                    testId="factory-mandate-proposal-diff"
                  />
                )}
              </div>
            );
          })}
        </section>
      )}
      {/* Outside the list: a refresh after a failed Accept or Dismiss can empty it. */}
      {resolveError !== null && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(resolveError)}
        </p>
      )}
      {proposalsFailed && (
        <div role="alert" className="flex items-center gap-2 text-sm">
          <span className="text-muted-foreground">Couldn’t load proposed changes.</span>
          <Button type="button" variant="outline" size="sm" onClick={onRetryProposals}>
            Try again
          </Button>
        </div>
      )}
      {canEdit && (
        <Tabs value={mode} onValueChange={(value) => setMode(value as "write" | "preview")}>
          <TabsList aria-label="Mandate view">
            <TabsTrigger value="write">Write</TabsTrigger>
            <TabsTrigger value="preview">Preview</TabsTrigger>
          </TabsList>
        </Tabs>
      )}
      {mode === "write" && canEdit ? (
        <Textarea
          aria-label="Mandate"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          placeholder="e.g. Keep the payments service fast and safe. Never push to main."
          aria-invalid={tooLarge || undefined}
          className="min-h-48 max-h-[55dvh] font-mono text-sm"
          readOnly={pending || resolving}
        />
      ) : (
        <div
          role="region"
          aria-label="Mandate preview"
          className="min-h-48 max-h-[55dvh] overflow-y-auto rounded-md border border-border px-4 py-3"
        >
          {draft.trim() ? (
            <FilePathAwareMessageResponse
              mode="static"
              breaks
              literalHtml
              className={MANDATE_PREVIEW_CLASS}
            >
              {draft}
            </FilePathAwareMessageResponse>
          ) : (
            <p className="text-sm text-muted-foreground">
              {canEdit ? "No mandate yet. Choose Write to add one." : "No mandate yet."}
            </p>
          )}
        </div>
      )}
      {/* Only a long mandate shows its size: over the limit, Save can't send it. */}
      {canEdit && (tooLarge || (large && mode === "write")) && (
        <p
          className={tooLarge ? "text-sm text-destructive" : "text-sm text-muted-foreground"}
          data-testid="factory-mandate-size"
        >
          {bytes.toLocaleString()} / {MANDATE_MAX_BYTES.toLocaleString()} bytes
          {tooLongToStore &&
            bytes <= MANDATE_MAX_BYTES &&
            " · Too long to store: non-ASCII text takes more room. Shorten it to save."}
          {large &&
            ` · Every session in this project loads the mandate, about ${Math.round(bytes / 4).toLocaleString()} tokens each. Consider trimming it.`}
        </p>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(error)}
        </p>
      )}
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={pending || resolving} onClick={onClose}>
          {canEdit && unsavedEdits ? "Cancel" : "Close"}
        </Button>
        {canEdit && (
          <Button
            type="submit"
            loading={pending}
            disabled={resolving || tooLarge || draft === baseline}
          >
            Save
          </Button>
        )}
      </DialogFooter>
    </form>
  );
}
