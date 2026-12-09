import { useState } from "react";
import { Button } from "@/components/ui/button";
import type { MandateProposal, Project } from "@/lib/projectsApi";
import { ProjectMandateDialog, useMandateProposalsForViewer } from "./ProjectMandateDialog";

const SUBJECT_CHARS = 60;

/** What one proposal is about: the section it replaces, else its first line without `#`s. */
function proposalSubject(proposal: MandateProposal): string {
  const firstLine = proposal.text.split("\n").find((line) => line.trim()) ?? "";
  const subject = (proposal.section ?? firstLine).replace(/^#+\s*/, "").trim();
  return subject.length > SUBJECT_CHARS ? `${subject.slice(0, SUBJECT_CHARS - 1)}…` : subject;
}

/** The banner's sentence: who proposed one change and what it's about, or how many wait. */
export function mandateProposalMessage(
  project: Project | undefined,
  proposals: MandateProposal[],
): string {
  if (proposals.length > 1) return `${proposals.length} proposed changes to the mandate`;
  const lead = project?.main_session_id;
  const who =
    lead && proposals[0]?.session_id === lead
      ? "Your Lead proposed a change to the mandate"
      : "A change to the mandate was proposed";
  const subject = proposals[0] ? proposalSubject(proposals[0]) : "";
  return subject ? `${who}: “${subject}”` : who;
}

/**
 * A mandate change waiting on the viewer, above the project's views. Only people who can
 * accept it see it; it goes once every proposal is accepted or dismissed.
 */
export function MandateProposalBanner({
  projectId,
  projectName,
}: {
  projectId: string;
  projectName: string;
}) {
  const { project, proposals } = useMandateProposalsForViewer(projectId);
  const [open, setOpen] = useState(false);
  return (
    <>
      {proposals.length > 0 && (
        <div
          className="mt-2 mb-2 flex flex-wrap items-center gap-3 rounded-[16px] border border-brand-accent/30 bg-brand-accent/5 px-3 py-2 text-sm"
          role="status"
          data-testid="project-mandate-proposal-banner"
        >
          <span aria-hidden className="size-2 shrink-0 rounded-full bg-brand-accent" />
          <p className="min-w-0 flex-1">
            <span className="font-medium">{mandateProposalMessage(project, proposals)}.</span>{" "}
            <span className="text-muted-foreground">
              Nothing changes until you accept {proposals.length > 1 ? "them" : "it"}.
            </span>
          </p>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setOpen(true)}
            componentId="project.mandate_proposal_banner.review"
          >
            Review
          </Button>
        </div>
      )}
      {open && <ProjectMandateDialog projectName={projectName} onClose={() => setOpen(false)} />}
    </>
  );
}
