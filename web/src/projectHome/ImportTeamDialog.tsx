import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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
import { useProjects } from "@/hooks/useConversations";
import {
  getTeamPack,
  importSetupProposal,
  listProjectShares,
  type SetupProposal,
} from "@/lib/projectsApi";
import { getTicketStages } from "@/lib/projectTicketsApi";
import { useAskLead } from "./askLead";
import { SetupProposalDialog, setupProposalKey } from "./SetupProposalReview";
import { useProjectIdentities } from "./useProjectIdentities";

/** What to copy from another project's team. */
export interface TeamImportChoices {
  roles: string[];
  stages: boolean;
  mandate: boolean;
  description: boolean;
}

/**
 * The request "Let the Lead adapt it" sends. The source is named by ID and its role names
 * only as quoted data, because both were written in another project.
 */
export function leadImportRequest(sourceProjectId: string, choices: TeamImportChoices): string {
  const yesNo = (on: boolean) => (on ? "yes" : "no");
  return (
    `Import a team from project id ${sourceProjectId}: read it with sys_project_team_read, ` +
    "adapt it to this project, and propose it with sys_project_setup_propose for me to " +
    `review. Roles to copy (names only): ${JSON.stringify(choices.roles)}. ` +
    `Copy stages: ${yesNo(choices.stages)}. Copy mandate: ${yesNo(choices.mandate)}. ` +
    `Copy description: ${yesNo(choices.description)}.`
  );
}

type ImportMode = "adapt" | "copy";

/** Copy a team from another of the owner's projects, through the Lead or as is. */
export function ImportTeamDialog({
  projectId,
  onClose,
}: {
  projectId: string;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const projects = useProjects();
  const sources = (projects.data ?? []).filter(
    (project): project is typeof project & { id: string } =>
      project.id !== null && project.id !== projectId,
  );
  const [sourceId, setSourceId] = useState("");
  const pack = useQuery({
    queryKey: ["team-pack", sourceId],
    queryFn: () => getTeamPack(sourceId),
    enabled: sourceId !== "",
  });
  const team = useProjectIdentities(projectId);
  const onTeam = new Set(
    (team.data ?? [])
      .filter((identity) => !identity.builtin)
      .map((identity) => identity.name.toLowerCase()),
  );
  const board = useQuery({
    queryKey: ["ticket-stages-usage", projectId],
    queryFn: () => getTicketStages(projectId, true),
  });
  const boardEmpty = board.data !== undefined && !board.data.occupied_stage_ids?.length;
  const [unticked, setUnticked] = useState<Set<string>>(new Set());
  const [stages, setStages] = useState(true);
  const [mandate, setMandate] = useState(false);
  const [description, setDescription] = useState(false);
  const [chosenMode, setMode] = useState<ImportMode>("adapt");
  const [review, setReview] = useState<SetupProposal | null>(null);
  const lead = useAskLead(projectId);
  // Without a Lead there's no one to adapt it, so it's copied as is.
  const mode: ImportMode = lead.available ? chosenMode : "copy";
  const shares = useQuery({
    queryKey: ["project-shares", projectId],
    queryFn: () => listProjectShares(projectId),
  });
  const shared = (shares.data?.data.length ?? 0) > 0;

  const copyable = (pack.data?.roles ?? []).filter((role) => !onTeam.has(role.name.toLowerCase()));
  const choices: TeamImportChoices = {
    roles: copyable.map((role) => role.name).filter((name) => !unticked.has(name)),
    stages: stages && boardEmpty && Boolean(pack.data?.stages),
    mandate: mandate && Boolean(pack.data?.mandate),
    description: description && Boolean(pack.data?.description),
  };
  const nothingChosen =
    !choices.roles.length && !choices.stages && !choices.mandate && !choices.description;
  const copy = useMutation({
    mutationFn: () => importSetupProposal(projectId, { source_project_id: sourceId, ...choices }),
    onSuccess: (proposal) => {
      void client.invalidateQueries({ queryKey: setupProposalKey(projectId) });
      setReview(proposal);
    },
  });
  const busy = copy.isPending || lead.ask.isPending;
  const proceed = () => {
    if (mode === "copy") copy.mutate();
    else
      lead.ask.mutate(leadImportRequest(sourceId, choices), {
        onSuccess: onClose,
      });
  };

  if (review !== null)
    return <SetupProposalDialog projectId={projectId} proposal={review} onClose={onClose} />;
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent
        className="max-h-[85dvh] overflow-y-auto sm:max-w-xl"
        data-testid="import-team-dialog"
      >
        <DialogHeader>
          <DialogTitle>Import a team</DialogTitle>
          <DialogDescription>
            Copy roles from another of your projects. You review everything before anyone is hired.
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-4 text-sm">
          <label className="flex flex-col gap-1">
            <span className="font-medium">Project</span>
            <select
              className="h-9 rounded-md border bg-background px-2"
              value={sourceId}
              disabled={busy}
              onChange={(event) => {
                setSourceId(event.target.value);
                setUnticked(new Set());
              }}
            >
              <option value="">Choose a project…</option>
              {sources.map((project) => (
                <option key={project.id} value={project.id}>
                  {project.name}
                </option>
              ))}
            </select>
          </label>
          {pack.isLoading && <p className="text-muted-foreground">Loading its team…</p>}
          {pack.error && (
            <p role="alert" className="text-destructive">
              {pack.error.message}
            </p>
          )}
          {pack.data && (
            <>
              <section aria-label="Roles" className="flex flex-col gap-2">
                {pack.data.roles.length === 0 && (
                  <p className="text-muted-foreground">That project has no roles to copy.</p>
                )}
                {pack.data.roles.map((role) => {
                  const already = onTeam.has(role.name.toLowerCase());
                  const id = `import-role-${role.name}`;
                  return (
                    <div key={role.name} className="flex items-start gap-2">
                      <Checkbox
                        id={id}
                        checked={!already && !unticked.has(role.name)}
                        disabled={busy || already}
                        onCheckedChange={(checked) => {
                          const next = new Set(unticked);
                          if (checked === true) next.delete(role.name);
                          else next.add(role.name);
                          setUnticked(next);
                        }}
                      />
                      <label htmlFor={id} className="min-w-0 flex-1">
                        <span className="block font-medium">{role.name}</span>
                        <span className="block text-muted-foreground">
                          {already ? "Already on the team" : role.summary}
                        </span>
                      </label>
                    </div>
                  );
                })}
              </section>
              <section aria-label="Also copy" className="flex flex-col gap-2">
                <ImportPart
                  id="import-stages"
                  label="Stages"
                  checked={choices.stages}
                  disabled={busy || !boardEmpty || !pack.data.stages}
                  note={
                    boardEmpty
                      ? (pack.data.stages?.stages ?? []).map((stage) => stage.name).join(" → ")
                      : "Only onto a board with no tickets"
                  }
                  onChange={setStages}
                />
                <ImportPart
                  id="import-mandate"
                  label="Mandate"
                  checked={choices.mandate}
                  disabled={busy || !pack.data.mandate}
                  note="Replaces this project's mandate"
                  onChange={setMandate}
                />
                <ImportPart
                  id="import-description"
                  label="Description"
                  checked={choices.description}
                  disabled={busy || !pack.data.description}
                  note="Replaces this project's description"
                  onChange={setDescription}
                />
              </section>
              <fieldset className="flex flex-col gap-1">
                <legend className="mb-1 font-medium">How</legend>
                <label className="flex items-start gap-2">
                  <input
                    type="radio"
                    name="import-mode"
                    checked={mode === "adapt"}
                    onChange={() => setMode("adapt")}
                    disabled={busy || !lead.available}
                  />
                  <span>
                    Let the Lead adapt it{" "}
                    <span className="text-muted-foreground">(Recommended)</span>
                    <span className="block text-muted-foreground">
                      It rewrites names specific to that project, then sends it for your review.
                    </span>
                  </span>
                </label>
                <label className="flex items-start gap-2">
                  <input
                    type="radio"
                    name="import-mode"
                    checked={mode === "copy"}
                    onChange={() => setMode("copy")}
                    disabled={busy}
                  />
                  <span>
                    Copy as is
                    <span className="block text-muted-foreground">
                      Review the copied text yourself before applying it.
                    </span>
                  </span>
                </label>
              </fieldset>
            </>
          )}
          {pack.data && (
            <ul className="flex list-disc flex-col gap-1 pl-5 text-xs text-muted-foreground">
              <li>Importing replaces any setup the Lead proposed that is waiting for review.</li>
              <li>Anyone you share this project with later will also see the copied text.</li>
              {shared && (
                <li data-testid="import-shared-warning">
                  This project is shared, so its members will see the copied text.
                </li>
              )}
            </ul>
          )}
          {(copy.error ?? lead.ask.error) && (
            <p role="alert" className="text-destructive">
              {(copy.error ?? lead.ask.error)?.message}
            </p>
          )}
        </div>
        <DialogFooter>
          <Button variant="ghost" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button disabled={busy || !pack.data || nothingChosen} onClick={proceed}>
            {mode === "copy" ? "Review the copy" : "Ask the Lead"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function ImportPart({
  id,
  label,
  checked,
  disabled,
  note,
  onChange,
}: {
  id: string;
  label: string;
  checked: boolean;
  disabled: boolean;
  note: string;
  onChange: (checked: boolean) => void;
}) {
  return (
    <div className="flex items-start gap-2">
      <Checkbox
        id={id}
        checked={checked}
        disabled={disabled}
        onCheckedChange={(value) => onChange(value === true)}
      />
      <label htmlFor={id} className="min-w-0 flex-1">
        <span className="block font-medium">{label}</span>
        <span className="block text-muted-foreground">{note}</span>
      </label>
    </div>
  );
}
