import { useState } from "react";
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
import { Textarea } from "@/components/ui/textarea";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  applySetupProposal,
  dismissSetupProposal,
  getSetupProposal,
  type SetupApplyResult,
  type SetupProposal,
} from "@/lib/projectsApi";
import { cn } from "@/lib/utils";
import { projectRecordKey, useProjectRecord } from "./useProjectAgentSession";
import { projectIdentitiesKey } from "./useProjectIdentities";

type SetupPart = "description" | "mandate" | "stages";

const PART_LABELS: Record<SetupPart, string> = {
  description: "Description",
  mandate: "Mandate",
  stages: "Stages",
};

/** The query key for a project's pending setup proposal. */
export function setupProposalKey(projectId: string | null) {
  return ["setup-proposal", projectId] as const;
}

/** The project's pending setup proposal, or `null`; off on servers without the feature. */
export function useSetupProposal(projectId: string | null) {
  const info = useServerInfo();
  const enabled = info !== "loading" && info.project_setup_proposals === true;
  return useQuery({
    queryKey: setupProposalKey(projectId),
    queryFn: () => getSetupProposal(projectId as string),
    enabled: projectId !== null && enabled,
    // The Lead proposes from its chat, so look again while someone is watching.
    refetchInterval: 10_000,
  });
}

/** The pending setup the owner should review, or `null` when there is none or it isn't theirs. */
export function useOwnersPendingSetup(projectId: string | null): SetupProposal | null {
  const project = useProjectRecord(projectId).data;
  const proposal = useSetupProposal(projectId).data ?? null;
  return project !== undefined && project.shared !== true ? proposal : null;
}

function proposedParts(proposal: SetupProposal): SetupPart[] {
  return (["description", "mandate", "stages"] as const).filter((part) => proposal[part] !== null);
}

/** "3 roles · mandate · stages", what a setup proposal covers. */
export function setupSummary(proposal: SetupProposal): string {
  const roles = proposal.roles.length;
  return [
    ...(roles ? [`${roles} ${roles === 1 ? "role" : "roles"}`] : []),
    ...proposedParts(proposal).map((part) => PART_LABELS[part].toLowerCase()),
  ].join(" · ");
}

/** A card that opens the review of the Lead's pending setup; shown to the owner only. */
export function SetupProposalBanner({
  projectId,
  className,
}: {
  projectId: string | null;
  className?: string;
}) {
  const proposal = useOwnersPendingSetup(projectId);
  const [open, setOpen] = useState(false);
  if (proposal === null || projectId === null) return null;
  return (
    <>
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
          <span className="font-medium">The Lead proposed a setup</span>
          <span className="text-muted-foreground"> · {setupSummary(proposal)}</span>
        </span>
        <Button size="sm" onClick={() => setOpen(true)}>
          Review
        </Button>
      </section>
      {open && (
        <SetupProposalDialog
          projectId={projectId}
          proposal={proposal}
          onClose={() => setOpen(false)}
        />
      )}
    </>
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
  onClose,
}: {
  projectId: string;
  proposal: SetupProposal;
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
  const apply = useMutation({
    mutationFn: () =>
      applySetupProposal(projectId, proposal.id, {
        description: chosenParts.has("description"),
        mandate: chosenParts.has("mandate"),
        stages: chosenParts.has("stages"),
        roles: [...chosenRoles],
        instructions: Object.fromEntries(
          Object.entries(edits).filter(([name]) => chosenRoles.has(name)),
        ),
      }),
    onSettled: refresh,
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
  const nothingChosen = chosenParts.size === 0 && chosenRoles.size === 0;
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
              The Lead has been told what was applied. New roles appear in the Team panel.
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
                      checked={chosenParts.has(part)}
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
                disabled={busy || nothingChosen || blankEdit}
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
