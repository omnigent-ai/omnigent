import { useState, type FormEvent } from "react";
import { SparklesIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { cn } from "@/lib/utils";
import { leadHiringRequest, useAskLead } from "./askLead";
import { ImportTeamDialog } from "./ImportTeamDialog";
import { IMPORT_TEAM_PARAM } from "./projectHomeNavigation";
import { useSearchParams } from "@/lib/routing";

/** Runs the Lead's setup skill; its chat opens beside the board. Align with *className*. */
export function SetUpTeamButton({
  setup,
  className,
}: {
  setup: ReturnType<typeof useAskLead>;
  className?: string;
}) {
  const { setUp } = setup;
  return (
    <div className={cn("flex flex-col gap-1", className)}>
      <Button size="sm" disabled={setUp.isPending} onClick={() => setUp.mutate()}>
        <SparklesIcon />
        Set up the team
      </Button>
      {setUp.error && (
        <p role="alert" className="text-xs text-destructive">
          Couldn't reach the Lead: {setUp.error.message}
        </p>
      )}
    </div>
  );
}

/** The Team panel's prompt while only the Lead is on the team; shown to the owner. */
export function TeamSetupCard({ projectId }: { projectId: string }) {
  const setup = useAskLead(projectId);
  const info = useServerInfo();
  const importSupported = info !== "loading" && info.project_setup_proposals === true;
  const [search, setSearch] = useSearchParams();
  // New project's "Copy from a project" lands here with the picker requested.
  const [importing, setImporting] = useState(() => search.has(IMPORT_TEAM_PARAM));
  const closeImport = () => {
    setImporting(false);
    if (search.has(IMPORT_TEAM_PARAM)) {
      const next = new URLSearchParams(search);
      next.delete(IMPORT_TEAM_PARAM);
      setSearch(next, { replace: true });
    }
  };
  if (!setup.available || !setup.owner) return null;
  return (
    <div
      className="mx-4 my-3 flex flex-col gap-2 rounded-lg border border-dashed p-3 text-sm"
      data-testid="team-setup-card"
    >
      <p className="font-medium">No teammates yet</p>
      <p className="text-muted-foreground">
        Tell the Lead what you need. It asks a few questions, then shows you a team to confirm
        before it hires anyone.
      </p>
      <div className="flex flex-wrap items-start gap-2">
        <SetUpTeamButton setup={setup} className="items-start" />
        {importSupported && (
          <Button size="sm" variant="outline" onClick={() => setImporting(true)}>
            Copy from a project
          </Button>
        )}
      </div>
      {importing && importSupported && (
        <ImportTeamDialog projectId={projectId} onClose={closeImport} />
      )}
    </div>
  );
}

/** The Team dialog's shortcut: describe who you need, and the Lead proposes the hire. */
export function AskLeadToHire({ projectId, onSent }: { projectId: string; onSent: () => void }) {
  const setup = useAskLead(projectId);
  const [need, setNeed] = useState("");
  if (!setup.available) return null;
  const { ask } = setup;
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!need.trim()) return;
    ask.mutate(leadHiringRequest(need), { onSuccess: onSent });
  };
  return (
    <form
      onSubmit={submit}
      className="mb-3 flex flex-col gap-1.5 border-b pb-3 text-sm"
      data-testid="project-team-ask-lead"
    >
      <label htmlFor="project-team-ask-lead-need">Describe who you need</label>
      <div className="flex gap-2">
        <Input
          id="project-team-ask-lead-need"
          value={need}
          maxLength={2000}
          placeholder="e.g. someone to own deploys to our test app"
          disabled={ask.isPending}
          onChange={(event) => setNeed(event.target.value)}
        />
        <Button type="submit" size="sm" disabled={ask.isPending || !need.trim()}>
          Ask the Lead
        </Button>
      </div>
      <span className="text-xs text-muted-foreground">
        The Lead suggests the roles, and checks with you before hiring more than one.
      </span>
      {ask.error && (
        <p role="alert" className="text-xs text-destructive">
          Couldn't reach the Lead: {ask.error.message}
        </p>
      )}
    </form>
  );
}
