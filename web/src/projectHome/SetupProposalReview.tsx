import { useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { SparklesIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  applySetupProposal,
  dismissSetupProposal,
  getSetupProposal,
  rejectSetupProposal,
  type ApplySetupInput,
  type RejectSetupInput,
  type SetupApplyResult,
  type SetupProposal,
} from "@/lib/projectsApi";
import { cn } from "@/lib/utils";
import { textLineDiff } from "@/lib/toolEditDiff";
import { TextLineDiff } from "./TextLineDiff";
import { useTicketStages } from "./useProjectTickets";
import { projectRecordKey, useProjectRecord } from "./useProjectAgentSession";
import { projectIdentitiesKey } from "./useProjectIdentities";

type SetupPart = "description" | "mandate" | "stages";

const PART_LABELS: Record<SetupPart, string> = {
  description: "Description",
  mandate: "Mandate",
  stages: "Stages",
};

/**
 * The query key for a project's pending setup proposal. It sits under `["project"]`, which
 * the server's projects_changed event refreshes, so a new proposal shows without waiting
 * for the next poll.
 */
export function setupProposalKey(projectId: string | null) {
  return ["project", projectId, "setup-proposal"] as const;
}

/** The project's pending setup proposal, or `null`; off on servers without the feature. */
export function useSetupProposal(projectId: string | null, { enabled = true } = {}) {
  const info = useServerInfo();
  const supported = info !== "loading" && info.project_setup_proposals === true;
  return useQuery({
    queryKey: setupProposalKey(projectId),
    queryFn: () => getSetupProposal(projectId as string),
    enabled: projectId !== null && supported && enabled,
    // The Lead proposes from its chat: look often while one waits, rarely otherwise.
    refetchInterval: (query) => (query.state.data ? 10_000 : 60_000),
  });
}

/** The pending setup the owner should review, or `null` when there is none or it isn't theirs. */
export function useOwnersPendingSetup(projectId: string | null): SetupProposal | null {
  return useOwnersSetupQuery(projectId).data ?? null;
}

/** The pending setup's query, polled for the project's owner only. */
function useOwnersSetupQuery(projectId: string | null) {
  const project = useProjectRecord(projectId).data;
  const owner = project !== undefined && project.shared !== true;
  return useSetupProposal(projectId, { enabled: owner });
}

function proposedParts(proposal: SetupProposal): SetupPart[] {
  return (["description", "mandate", "stages"] as const).filter((part) => proposal[part] !== null);
}

/** Whether *proposal* is the Lead's live setup, decided part by part, not an owner's import. */
export function isLiveSetup(proposal: SetupProposal): boolean {
  return proposal.proposed_by.session_id !== null;
}

/** How many of *proposal*'s roles and parts wait for the owner. */
export function setupWaiting(proposal: SetupProposal): number {
  return proposal.roles.length + proposedParts(proposal).length;
}

/** A line of markdown as plain text: no heading, list or quote marks. */
function plainLine(line: string): string {
  return line.replace(/^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)/, "").trim();
}

/** A text's first line of prose, as plain text, e.g. a description's preview; else its first heading. */
export function firstPlainLine(text: string): string {
  const lines = text.split("\n").filter((line) => line.trim());
  const prose = lines.find((line) => !/^\s*#/.test(line)) ?? lines[0] ?? "";
  return plainLine(prose);
}

/**
 * What a proposed mandate changes, for its preview: "+3 lines · Merges need your OK."
 * Counts the lines it adds and removes against *current*, then the first added rule.
 */
export function mandateChangePreview(current: string, proposed: string): string {
  if (!proposed.trim()) return "Clears the mandate";
  const lines = textLineDiff(current, proposed);
  const added = lines.filter((line) => line.kind === "added");
  const removed = lines.filter((line) => line.kind === "removed").length;
  const counts = [added.length ? `+${added.length}` : "", removed ? `−${removed}` : ""]
    .filter(Boolean)
    .join(" ");
  const texts = added.map((line) => line.text);
  // A rule says more than the heading above it.
  const rule = texts.find((text) => text.trim() && !/^\s*#/.test(text)) ?? texts.find(Boolean);
  const first = rule === undefined ? "" : plainLine(rule);
  if (!counts) return "No change to the current mandate";
  return [`${counts} ${added.length + removed === 1 ? "line" : "lines"}`, first]
    .filter(Boolean)
    .join(" · ");
}

/** Proposed stage names in order, marking ones the board doesn't have: "Design (new)". */
export function stagesPreview(
  proposed: { id: string; name: string }[],
  currentIds: ReadonlySet<string>,
): string {
  return proposed
    .map((stage) => (currentIds.has(stage.id) ? stage.name : `${stage.name} (new)`))
    .join(" → ");
}

/** "3 roles · mandate · stages", what a setup proposal covers. */
export function setupSummary(proposal: SetupProposal): string {
  const roles = proposal.roles.length;
  return [
    ...(roles ? [`${roles} ${roles === 1 ? "role" : "roles"}`] : []),
    ...proposedParts(proposal).map((part) => PART_LABELS[part].toLowerCase()),
  ].join(" · ");
}

/**
 * The owner's view of a pending setup: the Lead's live setup part by part, or a card that
 * opens the review of a copied one.
 */
export function SetupProposalBanner({
  projectId,
  className,
}: {
  projectId: string | null;
  className?: string;
}) {
  const query = useOwnersSetupQuery(projectId);
  const latest = query.data ?? null;
  // The proposal under review, kept as it was when opened: applying consumes it on the
  // server, and the Lead may replace it meanwhile.
  const [reviewing, setReviewing] = useState<SetupProposal | null>(null);
  const recheck = async () => {
    const fresh = (await query.refetch()).data ?? null;
    setReviewing((current) => (current && fresh && fresh.id === current.id ? fresh : current));
  };
  if (projectId === null) return null;
  return (
    <>
      {latest !== null && isLiveSetup(latest) && (
        <LiveSetup projectId={projectId} proposal={latest} className={className} />
      )}
      {latest !== null && !isLiveSetup(latest) && (
        <section
          aria-label="Proposed setup"
          data-testid="setup-proposal-banner"
          className={cn(
            "flex flex-wrap items-center gap-2 rounded-lg border border-brand-accent/40 bg-brand-accent/5 p-3 text-sm",
            className,
          )}
        >
          <SparklesIcon aria-hidden className="size-4 text-brand-accent" />
          <span className="min-w-0 flex-1">
            <span className="font-medium">A setup is waiting for you</span>
            <span className="text-muted-foreground"> · {setupSummary(latest)}</span>
          </span>
          <Button size="sm" onClick={() => setReviewing(latest)}>
            Review
          </Button>
        </section>
      )}
      {reviewing !== null && (
        <SetupProposalDialog
          key={reviewing.id}
          projectId={projectId}
          proposal={reviewing}
          replacedBy={latest !== null && latest.id !== reviewing.id ? latest : null}
          onReviewReplacement={() => setReviewing(latest)}
          onRecheck={recheck}
          onClose={() => setReviewing(null)}
        />
      )}
    </>
  );
}

export type LiveItem = { kind: "role"; name: string } | { kind: "part"; part: SetupPart };

function liveItemLabel(item: LiveItem): string {
  return item.kind === "role" ? item.name : PART_LABELS[item.part];
}

/** What accepting just *item* sends: that role or part, nothing else. */
function liveItemPick(item: LiveItem): ApplySetupInput {
  if (item.kind === "role")
    return { roles: [item.name], description: false, mandate: false, stages: false };
  return {
    roles: [],
    description: item.part === "description",
    mandate: item.part === "mandate",
    stages: item.part === "stages",
  };
}

function liveItemRejection(item: LiveItem): RejectSetupInput {
  return item.kind === "role" ? { roles: [item.name] } : { [item.part]: true };
}

/** The owner's edit of one proposed part, kept until they accept it or cancel. */
type LiveDraft =
  | { kind: "role"; name: string; persona: string }
  | { kind: "text"; text: string }
  | { kind: "stages"; stages: { id: string; name: string; instructions: string }[] };

function liveItemKey(item: LiveItem): string {
  return item.kind === "role" ? `role:${item.name}` : item.part;
}

/** A draft of *item* that starts from what the Lead proposed. */
function liveDraft(item: LiveItem, proposal: SetupProposal): LiveDraft {
  if (item.kind === "role") {
    const role = proposal.roles.find((each) => each.name === item.name);
    return { kind: "role", name: item.name, persona: role?.instructions ?? "" };
  }
  if (item.part === "stages")
    return {
      kind: "stages",
      stages: (proposal.stages?.stages ?? []).map((stage) => ({
        id: stage.id,
        name: stage.name,
        instructions: stage.instructions ?? "",
      })),
    };
  return { kind: "text", text: proposal[item.part] ?? "" };
}

/** Whether a draft can be accepted: names and personas can't be blank. */
function liveDraftComplete(draft: LiveDraft): boolean {
  if (draft.kind === "role") return Boolean(draft.name.trim() && draft.persona.trim());
  if (draft.kind === "stages") return draft.stages.every((stage) => stage.name.trim());
  return true;
}

/** Accepting *item* as the owner edited it: what the Lead proposed, plus the owner's wording. */
function liveEditedPick(
  item: LiveItem,
  draft: LiveDraft,
  proposal: SetupProposal,
): ApplySetupInput {
  const pick = liveItemPick(item);
  if (item.kind === "role" && draft.kind === "role") {
    const role = proposal.roles.find((each) => each.name === item.name);
    const name = draft.name.trim();
    return {
      ...pick,
      ...(name !== item.name ? { names: { [item.name]: name } } : {}),
      ...(role && draft.persona !== role.instructions
        ? { instructions: { [item.name]: draft.persona } }
        : {}),
    };
  }
  if (item.kind === "part" && draft.kind === "stages" && proposal.stages) {
    const edits = new Map(draft.stages.map((stage) => [stage.id, stage]));
    return {
      ...pick,
      stages_document: {
        ...proposal.stages,
        stages: proposal.stages.stages.map((stage) => {
          const edit = edits.get(stage.id);
          return edit
            ? { ...stage, name: edit.name.trim(), instructions: edit.instructions }
            : stage;
        }),
      },
    };
  }
  if (item.kind === "part" && draft.kind === "text")
    return item.part === "mandate"
      ? { ...pick, mandate_text: draft.text }
      : { ...pick, description_text: draft.text };
  return pick;
}

/** The server refused a decision because the Lead's newer update replaced the proposal. */
function isReplacedError(error: unknown): boolean {
  return error instanceof Error && error.message.includes("replaced by a newer proposal");
}

/** Whether *item* says the same in the Lead's newer *after* as in *before*, so it can still apply. */
export function sameLiveItem(item: LiveItem, before: SetupProposal, after: SetupProposal): boolean {
  if (item.kind === "role") {
    const find = (proposal: SetupProposal) =>
      proposal.roles.find((role) => role.name === item.name);
    const [was, now] = [find(before), find(after)];
    return was !== undefined && now !== undefined && JSON.stringify(was) === JSON.stringify(now);
  }
  return (
    after[item.part] !== null &&
    !after.stale.includes(item.part) &&
    JSON.stringify(before[item.part]) === JSON.stringify(after[item.part])
  );
}

/**
 * The Lead's live setup, for the owner: each proposed role and part with Accept and Reject.
 * The Lead hears every decision, so the interview carries on from it.
 */
function LiveSetup({
  projectId,
  proposal,
  className,
}: {
  projectId: string;
  proposal: SetupProposal;
  className?: string;
}) {
  const client = useQueryClient();
  const currentMandate = useProjectRecord(projectId).data?.mandate ?? "";
  const board = useTicketStages(projectId);
  const currentStageIds = new Set((board.data?.stages ?? []).map((stage) => stage.id));
  const [shown, setShown] = useState(true);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  // The part being edited, and every draft so far; a Lead update never overwrites a draft.
  const [editing, setEditing] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, LiveDraft>>({});
  const parts = proposedParts(proposal);
  const waiting = setupWaiting(proposal);
  const ready = (part: SetupPart) => parts.includes(part) && !proposal.stale.includes(part);
  const refresh = () => {
    void client.invalidateQueries({ queryKey: setupProposalKey(projectId) });
    void client.invalidateQueries({ queryKey: projectIdentitiesKey(projectId) });
    void client.invalidateQueries({ queryKey: projectRecordKey(projectId) });
  };
  const reportFailures = (results: SetupApplyResult[]) => {
    const failed = results.filter(
      (result) => result.status === "failed" || result.status === "stale",
    );
    setProblem(
      failed.length
        ? failed
            .map((result) => {
              const label =
                result.item === "role" ? (result.name ?? "Role") : PART_LABELS[result.item];
              return `${label}: ${RESULT_LABELS[result.status]}${result.detail ? ` (${result.detail})` : ""}`;
            })
            .join(". ")
        : null,
    );
  };
  const decide = useMutation({
    mutationFn: async ({
      item,
      accept,
      draft,
    }: {
      item: LiveItem;
      accept: boolean;
      draft?: LiveDraft;
    }) => {
      const pick = draft ? liveEditedPick(item, draft, proposal) : liveItemPick(item);
      const send = async (target: SetupProposal) =>
        accept
          ? (await applySetupProposal(projectId, target.id, pick)).results
          : (await rejectSetupProposal(projectId, target.id, liveItemRejection(item)), []);
      try {
        return await send(proposal);
      } catch (error) {
        if (!isReplacedError(error)) throw error;
        // The Lead updated its setup meanwhile: decide again only if this part didn't change,
        // and never on an owner's copy that replaced it, which one accept would use up.
        const latest = await getSetupProposal(projectId);
        if (latest === null || !isLiveSetup(latest) || !sameLiveItem(item, proposal, latest)) {
          throw new Error(
            `The Lead just updated ${liveItemLabel(item)}. Check it, then decide again.`,
            { cause: error },
          );
        }
        return send(latest);
      }
    },
    onSuccess: (results, { item }) => {
      reportFailures(results);
      // A decided part is done with: drop its draft.
      const key = liveItemKey(item);
      setDrafts(({ [key]: _decided, ...rest }) => rest);
      setEditing((current) => (current === key ? null : current));
    },
    onError: (error) => setProblem(error.message),
    onSettled: refresh,
  });
  const acceptAll = useMutation({
    mutationFn: async () =>
      (
        await applySetupProposal(projectId, proposal.id, {
          description: ready("description"),
          mandate: ready("mandate"),
          stages: ready("stages"),
        })
      ).results,
    onSuccess: reportFailures,
    onError: (error) =>
      setProblem(
        isReplacedError(error)
          ? "The Lead just updated the setup. Check it, then accept again."
          : error.message,
      ),
    onSettled: refresh,
  });
  const end = useMutation({
    mutationFn: () => dismissSetupProposal(projectId, proposal.id),
    onError: (error) => setProblem(error.message),
    onSettled: refresh,
  });
  const busy = decide.isPending || acceptAll.isPending || end.isPending;
  const startEditing = (item: LiveItem) => {
    const key = liveItemKey(item);
    setDrafts((current) =>
      current[key] ? current : { ...current, [key]: liveDraft(item, proposal) },
    );
    setExpanded(null);
    setEditing(key);
  };
  const updateDraft = (key: string, draft: LiveDraft) =>
    setDrafts((current) => ({ ...current, [key]: draft }));
  const editor = (item: LiveItem, draft: LiveDraft) => {
    const key = liveItemKey(item);
    const label = liveItemLabel(item);
    return (
      <div className="flex flex-col gap-2" data-testid="live-setup-editor">
        {draft.kind === "role" && (
          <>
            <Input
              aria-label={`${label} name`}
              // The server's limit for a role name; it also refuses the Lead's reserved names.
              maxLength={60}
              value={draft.name}
              disabled={busy}
              onChange={(event) => updateDraft(key, { ...draft, name: event.target.value })}
            />
            <Textarea
              aria-label={`${label} persona`}
              className="min-h-32 text-xs"
              value={draft.persona}
              disabled={busy}
              onChange={(event) => updateDraft(key, { ...draft, persona: event.target.value })}
            />
          </>
        )}
        {draft.kind === "text" && (
          <Textarea
            aria-label={`${label} text`}
            // The mandate is long; its box starts tall and can be resized.
            className={cn(
              "text-xs",
              item.kind === "part" && item.part === "mandate" ? "min-h-64" : "min-h-24",
            )}
            value={draft.text}
            disabled={busy}
            onChange={(event) => updateDraft(key, { ...draft, text: event.target.value })}
          />
        )}
        {draft.kind === "stages" &&
          draft.stages.map((stage, index) => (
            <div key={stage.id} className="flex flex-col gap-1">
              <Input
                aria-label={`Stage ${index + 1} name`}
                value={stage.name}
                disabled={busy}
                onChange={(event) =>
                  updateDraft(key, {
                    ...draft,
                    stages: draft.stages.map((each, at) =>
                      at === index ? { ...each, name: event.target.value } : each,
                    ),
                  })
                }
              />
              <Textarea
                aria-label={`Stage ${index + 1} instructions`}
                className="min-h-12 text-xs"
                placeholder="No instructions"
                value={stage.instructions}
                disabled={busy}
                onChange={(event) =>
                  updateDraft(key, {
                    ...draft,
                    stages: draft.stages.map((each, at) =>
                      at === index ? { ...each, instructions: event.target.value } : each,
                    ),
                  })
                }
              />
            </div>
          ))}
        <div className="flex justify-end gap-1">
          <Button
            variant="ghost"
            size="xs"
            disabled={busy}
            onClick={() => {
              setDrafts(({ [key]: _cancelled, ...rest }) => rest);
              setEditing(null);
            }}
          >
            Cancel
          </Button>
          <Button
            size="xs"
            aria-label={`Accept edited ${label}`}
            disabled={busy || !liveDraftComplete(draft)}
            onClick={() => decide.mutate({ item, accept: true, draft })}
          >
            Accept edited
          </Button>
        </div>
      </div>
    );
  };
  const row = (item: LiveItem, summary: string, detail: ReactNode, detailLabel: string) => {
    const label = liveItemLabel(item);
    const stale = item.kind === "part" && proposal.stale.includes(item.part);
    const key = liveItemKey(item);
    const draft = editing === key ? drafts[key] : undefined;
    return (
      <li
        key={key}
        className="flex flex-col gap-1 rounded-md border bg-background p-2"
        data-testid="live-setup-item"
      >
        <span className="block font-medium">{label}</span>
        {draft ? (
          editor(item, draft)
        ) : (
          <>
            {summary && (
              <span className="line-clamp-2 text-xs text-muted-foreground">{summary}</span>
            )}
            {stale && (
              <span role="note" className="block text-xs text-destructive">
                It changed since the Lead proposed this. Reject it, or ask the Lead for a new one.
              </span>
            )}
            {detail && expanded === key && (
              <div className="max-h-64 overflow-y-auto text-xs">{detail}</div>
            )}
            <div className="flex items-center gap-1">
              {detail && (
                <Button
                  variant="link"
                  size="xs"
                  className="h-auto p-0 text-xs"
                  aria-expanded={expanded === key}
                  onClick={() => setExpanded(expanded === key ? null : key)}
                >
                  {expanded === key ? "Hide" : detailLabel}
                </Button>
              )}
              <span className="flex-1" />
              <Button
                variant="ghost"
                size="xs"
                aria-label={`Reject ${label}`}
                disabled={busy}
                onClick={() => decide.mutate({ item, accept: false })}
              >
                Reject
              </Button>
              <Button
                variant="outline"
                size="xs"
                aria-label={`Edit ${label}`}
                disabled={busy || stale}
                onClick={() => startEditing(item)}
              >
                Edit
              </Button>
              <Button
                size="xs"
                aria-label={`Accept ${label}`}
                disabled={busy || stale}
                onClick={() => decide.mutate({ item, accept: true })}
              >
                Accept
              </Button>
            </div>
          </>
        )}
      </li>
    );
  };
  return (
    <section
      aria-label="Setup with the Lead"
      data-testid="live-setup"
      className={cn(
        "flex flex-col gap-2 rounded-lg border border-brand-accent/40 bg-brand-accent/5 p-3 text-sm",
        className,
      )}
    >
      <div className="flex items-center gap-2">
        <SparklesIcon aria-hidden className="size-4 text-brand-accent" />
        <span className="min-w-0 flex-1 font-medium">
          Setting up with the Lead
          {waiting > 0 && (
            <span className="font-normal text-muted-foreground"> · {waiting} waiting for you</span>
          )}
        </span>
        {waiting > 0 && (
          <Button variant="ghost" size="xs" aria-expanded={shown} onClick={() => setShown(!shown)}>
            {shown ? "Hide" : "Show"}
          </Button>
        )}
      </div>
      {waiting === 0 ? (
        <p className="text-muted-foreground">
          The Lead is asking about your project in its chat. What it proposes shows up here for you
          to accept or reject.
        </p>
      ) : (
        shown && (
          <ul className="flex max-h-[50dvh] flex-col gap-2 overflow-y-auto">
            {proposal.roles.map((role) =>
              row(
                { kind: "role", name: role.name },
                role.summary,
                <p className="whitespace-pre-wrap text-muted-foreground">{role.instructions}</p>,
                "Show persona",
              ),
            )}
            {proposal.mandate !== null &&
              row(
                { kind: "part", part: "mandate" },
                mandateChangePreview(currentMandate, proposal.mandate),
                <TextLineDiff
                  before={currentMandate}
                  after={proposal.mandate}
                  testId="live-setup-mandate-diff"
                />,
                "Show changes",
              )}
            {proposal.stages !== null &&
              row(
                { kind: "part", part: "stages" },
                stagesPreview(proposal.stages.stages ?? [], currentStageIds),
                <ul className="flex flex-col gap-1 text-muted-foreground">
                  {(proposal.stages.stages ?? []).map((stage) => (
                    <li key={stage.id}>
                      <span className="font-medium text-foreground">{stage.name}</span>
                      {stage.instructions ? `: ${stage.instructions}` : ""}
                    </li>
                  ))}
                </ul>,
                "Show stages",
              )}
            {proposal.description !== null &&
              row(
                { kind: "part", part: "description" },
                firstPlainLine(proposal.description) || "Clears the description",
                <p className="whitespace-pre-wrap text-muted-foreground">{proposal.description}</p>,
                "Show all",
              )}
          </ul>
        )
      )}
      {problem && (
        <p role="alert" className="text-xs text-destructive">
          {problem}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        {waiting > 1 && (
          <Button size="xs" disabled={busy} onClick={() => acceptAll.mutate()}>
            Accept all
          </Button>
        )}
        <Button
          size="xs"
          variant="ghost"
          className="ml-auto"
          disabled={busy}
          onClick={() => end.mutate()}
        >
          End setup
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Roles start when you accept them. The Lead hears each decision.
      </p>
    </section>
  );
}

const RESULT_LABELS: Record<SetupApplyResult["status"], string> = {
  applied: "Done",
  skipped: "Skipped",
  stale: "Changed since proposed, not applied",
  failed: "Failed",
};

/** Review the Lead's proposed setup: untick or edit parts, then apply or dismiss it. */
export function SetupProposalDialog({
  projectId,
  proposal,
  replacedBy = null,
  onReviewReplacement,
  onRecheck,
  onClose,
}: {
  projectId: string;
  /** The proposal as it was when the owner opened the review. */
  proposal: SetupProposal;
  /** A newer proposal from the Lead, which this one can no longer be applied over. */
  replacedBy?: SetupProposal | null;
  onReviewReplacement?: () => void;
  /** Refresh the proposal's stale marks after the server refused a stale part. */
  onRecheck?: () => void;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const parts = proposedParts(proposal);
  const [chosenParts, setChosenParts] = useState<Set<SetupPart>>(
    () => new Set(parts.filter((part) => !proposal.stale.includes(part))),
  );
  const [chosenRoles, setChosenRoles] = useState<Set<string>>(
    () => new Set(proposal.roles.map((role) => role.name)),
  );
  const [editing, setEditing] = useState<string | null>(null);
  const [edits, setEdits] = useState<Record<string, string>>({});
  const refresh = () => {
    void client.invalidateQueries({ queryKey: setupProposalKey(projectId) });
    void client.invalidateQueries({ queryKey: projectIdentitiesKey(projectId) });
    void client.invalidateQueries({ queryKey: projectRecordKey(projectId) });
  };
  // A part that went stale can't be applied, so it's never sent even if it was ticked.
  const applicable = (part: SetupPart) => chosenParts.has(part) && !proposal.stale.includes(part);
  const apply = useMutation({
    mutationFn: () =>
      applySetupProposal(projectId, proposal.id, {
        description: applicable("description"),
        mandate: applicable("mandate"),
        stages: applicable("stages"),
        roles: [...chosenRoles],
        instructions: Object.fromEntries(
          Object.entries(edits).filter(([name]) => chosenRoles.has(name)),
        ),
      }),
    onSuccess: refresh,
    // A 409 means a part went stale or the Lead replaced the proposal: show the latest marks.
    onError: () => onRecheck?.(),
  });
  const dismiss = useMutation({
    mutationFn: () => dismissSetupProposal(projectId, proposal.id),
    onSuccess: onClose,
    onSettled: refresh,
  });
  const busy = apply.isPending || dismiss.isPending;
  const toggle = <T,>(set: Set<T>, value: T, on: boolean) => {
    const next = new Set(set);
    if (on) next.add(value);
    else next.delete(value);
    return next;
  };
  const nothingChosen = !parts.some(applicable) && chosenRoles.size === 0;
  const blankEdit = Object.entries(edits).some(
    ([name, text]) => chosenRoles.has(name) && !text.trim(),
  );
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent
        className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl"
        data-testid="setup-proposal-dialog"
      >
        <DialogHeader>
          <DialogTitle>Proposed setup</DialogTitle>
          <DialogDescription>{proposal.reason}</DialogDescription>
        </DialogHeader>
        {apply.data ? (
          <section aria-label="What was applied" className="flex flex-col gap-2 text-sm">
            <ul className="flex flex-col gap-1" data-testid="setup-apply-results">
              {apply.data.results.map((result) => {
                const label =
                  result.item === "role" ? (result.name ?? "Role") : PART_LABELS[result.item];
                return (
                  <li key={`${result.item}:${result.name ?? ""}`} className="flex gap-2">
                    <span className="font-medium">{label}</span>
                    <span
                      className={cn(
                        "text-muted-foreground",
                        (result.status === "failed" || result.status === "stale") &&
                          "text-destructive",
                      )}
                    >
                      {RESULT_LABELS[result.status]}
                      {result.detail ? `: ${result.detail}` : ""}
                    </span>
                  </li>
                );
              })}
            </ul>
            <p className="text-xs text-muted-foreground">
              {apply.data.notified === true && "The Lead has been told what was applied. "}
              New roles appear in the Team panel.
            </p>
          </section>
        ) : (
          <div className="flex flex-col gap-4 text-sm">
            {proposal.roles.length > 0 && (
              <section aria-labelledby="setup-team-heading" className="flex flex-col gap-2">
                <h3 id="setup-team-heading" className="font-medium">
                  Team
                </h3>
                {proposal.roles.map((role) => (
                  <div key={role.name} className="flex flex-col gap-1 rounded-md border p-2">
                    <div className="flex items-start gap-2">
                      <Checkbox
                        id={`setup-role-${role.name}`}
                        checked={chosenRoles.has(role.name)}
                        disabled={busy}
                        onCheckedChange={(checked) =>
                          setChosenRoles(toggle(chosenRoles, role.name, checked === true))
                        }
                      />
                      <label htmlFor={`setup-role-${role.name}`} className="min-w-0 flex-1">
                        <span className="block font-medium">{role.name}</span>
                        <span className="block text-muted-foreground">{role.summary}</span>
                      </label>
                      <Button
                        variant="ghost"
                        size="xs"
                        aria-expanded={editing === role.name}
                        onClick={() => setEditing(editing === role.name ? null : role.name)}
                      >
                        {editing === role.name ? "Hide persona" : "Edit persona"}
                      </Button>
                    </div>
                    {editing === role.name && (
                      <Textarea
                        aria-label={`${role.name} persona`}
                        className="min-h-32 text-xs"
                        value={edits[role.name] ?? role.instructions}
                        disabled={busy}
                        onChange={(event) =>
                          setEdits({ ...edits, [role.name]: event.target.value })
                        }
                      />
                    )}
                  </div>
                ))}
              </section>
            )}
            {parts.map((part) => {
              const stale = proposal.stale.includes(part);
              const preview =
                part === "stages"
                  ? (proposal.stages?.stages ?? []).map((stage) => stage.name).join(" → ")
                  : (proposal[part] ?? "") || "(clear it)";
              return (
                <section key={part} className="flex flex-col gap-1 rounded-md border p-2">
                  <div className="flex items-center gap-2">
                    <Checkbox
                      id={`setup-part-${part}`}
                      checked={chosenParts.has(part) && !stale}
                      disabled={busy || stale}
                      onCheckedChange={(checked) =>
                        setChosenParts(toggle(chosenParts, part, checked === true))
                      }
                    />
                    <label htmlFor={`setup-part-${part}`} className="font-medium">
                      {PART_LABELS[part]}
                    </label>
                  </div>
                  {stale && (
                    <p role="note" className="text-xs text-destructive">
                      It changed since the Lead proposed this, so it can't be applied. Ask the Lead
                      for a new proposal.
                    </p>
                  )}
                  <p className="line-clamp-4 text-xs whitespace-pre-wrap text-muted-foreground">
                    {preview}
                  </p>
                </section>
              );
            })}
            <p className="text-xs text-muted-foreground">
              Roles start their sessions when you apply. You can change them later in Edit team.
            </p>
          </div>
        )}
        {replacedBy !== null && !apply.data && (
          <div
            role="alert"
            className="flex flex-wrap items-center gap-2 rounded-md border border-destructive/40 p-2 text-sm"
          >
            <span className="min-w-0 flex-1">
              The Lead replaced this with a newer proposal, so it can't be applied.
            </span>
            <Button size="sm" variant="outline" onClick={onReviewReplacement}>
              Review the new one
            </Button>
          </div>
        )}
        {(apply.error ?? dismiss.error) && (
          <p role="alert" className="text-sm text-destructive">
            {(apply.error ?? dismiss.error)?.message}
          </p>
        )}
        <DialogFooter>
          {apply.data ? (
            <Button onClick={onClose}>Close</Button>
          ) : (
            <>
              <Button variant="ghost" disabled={busy} onClick={() => dismiss.mutate()}>
                Dismiss
              </Button>
              <Button
                disabled={busy || nothingChosen || blankEdit || replacedBy !== null}
                onClick={() => apply.mutate()}
                data-testid="setup-proposal-apply"
              >
                Apply
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
