// "How this project works": every rule the project's agents follow, in one place.
// The owner (and, for the Mandate, product approvers) edits through the existing
// dialogs; everyone else reads. Nothing here changes who may edit what.

import {
  AlertTriangleIcon,
  BadgeCheckIcon,
  EyeIcon,
  FileTextIcon,
  ListOrderedIcon,
  PencilIcon,
  Settings2Icon,
  UsersIcon,
} from "lucide-react";
import { type ReactNode, useState } from "react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useViewerId } from "@/hooks/useViewerId";
import { isCancelledStage, type TicketStage } from "@/lib/projectTicketsApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { ProjectSettingsDialog } from "@/shell/ProjectSettingsDialog";
import {
  ProjectBoardReadersSection,
  ProjectProductApproversSection,
  ProjectReviewersSection,
  ProjectSharingSection,
} from "@/shell/ProjectSharing";
import { ProjectTransferSection } from "@/shell/ProjectTransfer";
import {
  canEditMandate,
  canEditStages,
  ProjectMandateDialog,
  usePendingMandateProposals,
  useProjectMandate,
} from "./ProjectMandateDialog";
import { ProjectTicketStagesDialog } from "./ProjectTicketStagesDialog";
import { type SectionNavItem, SectionNavLayout, useSelectedSection } from "./SectionNav";
import { TicketLoadError } from "./TicketControls";
import { TicketMarkdown } from "./ticketImages";
import { useProjectIdentities } from "./useProjectIdentities";
import { useTicketProject, useTicketStages, useTicketStagesEnabled } from "./useProjectTickets";

/** What each sign-off label means, in the owner's and a teammate's terms. */
const SIGN_OFFS: { label: string; name: string; when: string; who: string }[] = [
  {
    label: "approved",
    name: "Review",
    when: "Every code change, before it lands.",
    who: "The Reviewer, for the exact commit it checked. Any new commit clears it.",
  },
  {
    label: "product-ok",
    name: "Product approval",
    when: "A new feature someone other than the owner asked for.",
    who: "The owner or a product approver, themselves.",
  },
  {
    label: "risk-ok",
    name: "Risk approval",
    when: "Changes to permissions, database migrations, data deletion or these rules.",
    who: "The owner or a product approver, even on a change they asked for.",
  },
  {
    label: "owner-ok",
    name: "Owner approval",
    when: "A pull request from outside the project.",
    who: "The owner only, for the approved commit.",
  },
];

/** Page sections, in reading order; the side list shows one at a time. */
type SectionKey = "mandate" | "stages" | "approvals" | "people" | "advanced";
const SECTIONS: Record<SectionKey, Omit<SectionNavItem<SectionKey>, "attention">> = {
  mandate: { key: "mandate", label: "Mandate", icon: FileTextIcon },
  stages: { key: "stages", label: "Stages", icon: ListOrderedIcon },
  approvals: { key: "approvals", label: "Who approves what", icon: BadgeCheckIcon },
  people: { key: "people", label: "People", icon: UsersIcon },
  advanced: { key: "advanced", label: "Advanced", icon: Settings2Icon },
};

function RulesSection({
  title,
  action,
  children,
  testId,
}: {
  title: string;
  action?: ReactNode;
  children: ReactNode;
  testId: string;
}) {
  return (
    <section aria-label={title} className="max-w-[48rem] space-y-3" data-testid={testId}>
      <div className="flex min-h-8 items-center gap-2">
        <h2 className="min-w-0 flex-1 text-[length:calc(var(--text-ui)+2px)] font-semibold">
          {title}
        </h2>
        {action}
      </div>
      {children}
    </section>
  );
}

function MandateRules({ projectName, projectId }: { projectName: string; projectId: string }) {
  const project = useProjectMandate(projectId);
  const viewerId = useViewerId();
  const [open, setOpen] = useState(false);
  const canEdit = canEditMandate(project.data, viewerId);
  const mandate = (project.data?.mandate ?? "").trim();
  const pending = project.data?.mandate_proposals?.length ?? 0;
  return (
    <RulesSection
      title="Mandate"
      testId="project-rules-mandate"
      action={
        <Button
          variant="ghost"
          size="sm"
          onClick={() => setOpen(true)}
          data-testid="project-rules-mandate-open"
        >
          {canEdit ? <PencilIcon aria-hidden /> : <EyeIcon aria-hidden />}
          {canEdit ? (mandate ? "Edit mandate" : "Write mandate") : "View"}
        </Button>
      }
    >
      <p className="text-sm text-muted-foreground">
        Bounds every agent in the project follows, including the Lead and its workers.{" "}
        {canEdit
          ? "You can change it."
          : "Only the owner or a product approver can change it; agents can only propose changes."}
      </p>
      {pending > 0 &&
        (canEdit ? (
          <div
            className="flex items-center gap-3 rounded-lg border border-brand-accent/30 bg-brand-accent/5 px-3 py-2"
            data-testid="project-rules-mandate-pending"
          >
            <span aria-hidden className="size-2 shrink-0 rounded-full bg-brand-accent" />
            <p className="min-w-0 flex-1 text-sm font-medium">
              {pending === 1 ? "1 proposed change" : `${pending} proposed changes`} to the mandate
            </p>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setOpen(true)}
              data-testid="project-rules-mandate-review"
            >
              Review
            </Button>
          </div>
        ) : (
          <p className="text-sm font-medium" data-testid="project-rules-mandate-pending">
            {pending === 1 ? "1 proposed change" : `${pending} proposed changes`} waiting for the
            owner or a product approver.
          </p>
        ))}
      {project.isPending ? (
        <Spinner aria-label="Loading mandate" />
      ) : mandate ? (
        <div className="rounded-md bg-muted/50 px-4 py-3">
          <TicketMarkdown className="text-sm leading-relaxed">{mandate}</TicketMarkdown>
        </div>
      ) : (
        <p className="rounded-md bg-muted/50 px-4 py-3 text-sm text-muted-foreground">
          No mandate yet.
        </p>
      )}
      {open && <ProjectMandateDialog projectName={projectName} onClose={() => setOpen(false)} />}
    </RulesSection>
  );
}

const REVIEW_STAGE_HINT = "Tickets moved here go to the project's Reviewer";

/** An end stage's tag on the Rules page: what finishing there counts as. */
function endStageTag(stage: TicketStage): string {
  return isCancelledStage(stage) ? "Ends · Cancelled" : "Ends · Done";
}

function StageRules({ projectName, projectId }: { projectName: string; projectId: string }) {
  const stages = useTicketStages(projectId);
  const project = useProjectMandate(projectId);
  const identities = useProjectIdentities(projectId);
  const viewerId = useViewerId();
  const canEdit = canEditStages(project.data, viewerId);
  const [open, setOpen] = useState(false);
  const reviewStageId = stages.data?.review_stage_id;
  // Older servers don't report a review stage, so only a known gap warns.
  const reviewerUnreachable =
    reviewStageId === null &&
    (identities.data ?? []).some((identity) => identity.name.toLowerCase() === "reviewer");
  return (
    <RulesSection
      title="Stages"
      testId="project-rules-stages"
      action={
        stages.supported &&
        canEdit && (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setOpen(true)}
            data-testid="project-rules-stages-edit"
          >
            <PencilIcon aria-hidden />
            Edit stages
          </Button>
        )
      }
    >
      <p className="text-sm text-muted-foreground">
        The board's columns, in order. Tickets start in the first, and moving one into an end stage
        finishes it; only Done ones count as delivered. Agents follow each stage's instructions.
        {!canEdit && " Only the owner or a product approver can change them."}
      </p>
      {reviewerUnreachable && (
        <Alert data-testid="project-rules-review-warning">
          <AlertTriangleIcon aria-hidden className="text-status-yellow" />
          <AlertTitle>Tickets never reach the Reviewer</AlertTitle>
          <AlertDescription>
            None of these stages is the review stage, so tickets moved to review aren't handed to
            the project's Reviewer.{" "}
            {canEdit
              ? "Edit stages and pick the review stage."
              : "Ask the owner or a product approver to pick the review stage."}
          </AlertDescription>
        </Alert>
      )}
      <ol className="divide-y divide-border">
        {(stages.data?.stages ?? []).map((stage, index) => (
          <li
            key={stage.id}
            className="grid grid-cols-[2rem_1fr] gap-x-2 py-2.5 @min-[40rem]/rules:grid-cols-[2rem_9rem_1fr_auto]"
            data-testid="project-rules-stage"
          >
            <span aria-hidden className="pt-px text-xs text-muted-foreground tabular-nums">
              {String(index + 1).padStart(2, "0")}
            </span>
            <p className="flex items-center gap-2 text-sm font-semibold">
              <span className="sr-only">{index + 1}. </span>
              {stage.name}
              {stage.is_complete && (
                <span className="rounded-full border border-border px-2 py-px text-xs font-normal text-muted-foreground @min-[40rem]/rules:hidden">
                  {endStageTag(stage)}
                </span>
              )}
              {stage.id === reviewStageId && (
                <span
                  className="rounded-full border border-border px-2 py-px text-xs font-normal whitespace-nowrap text-muted-foreground @min-[40rem]/rules:hidden"
                  title={REVIEW_STAGE_HINT}
                  data-testid="project-rules-review-stage"
                >
                  Review stage
                </span>
              )}
            </p>
            <div className="col-start-2 min-w-0 @min-[40rem]/rules:col-start-3">
              {stage.instructions.trim() ? (
                <TicketMarkdown className="text-sm text-muted-foreground">
                  {stage.instructions}
                </TicketMarkdown>
              ) : (
                <p className="text-sm text-muted-foreground">No instructions</p>
              )}
            </div>
            {/* Wide rows keep the tags in their own column, clear of the stage name. */}
            {(stage.is_complete || stage.id === reviewStageId) && (
              <span aria-hidden className="hidden gap-1 self-start @min-[40rem]/rules:flex">
                {stage.id === reviewStageId && (
                  <span
                    className="rounded-full border border-border px-2 py-px text-xs whitespace-nowrap text-muted-foreground"
                    title={REVIEW_STAGE_HINT}
                  >
                    Review stage
                  </span>
                )}
                {stage.is_complete && (
                  <span className="rounded-full border border-border px-2 py-px text-xs whitespace-nowrap text-muted-foreground">
                    {endStageTag(stage)}
                  </span>
                )}
              </span>
            )}
          </li>
        ))}
      </ol>
      {open && (
        <ProjectTicketStagesDialog projectName={projectName} onClose={() => setOpen(false)} />
      )}
    </RulesSection>
  );
}

function ApprovalRules({ projectId }: { projectId: string }) {
  return (
    <RulesSection title="Who approves what" testId="project-rules-approvals">
      <p className="text-sm text-muted-foreground">
        A change lands only once it has every sign-off it needs. The Reviewer gives the review
        approval; only people can give the others, never agents.
      </p>
      <dl className="divide-y divide-border">
        {SIGN_OFFS.map((signOff) => (
          <div
            key={signOff.label}
            className="space-y-0.5 py-3"
            data-testid="project-rules-sign-off"
          >
            <dt className="text-sm font-semibold">{signOff.name}</dt>
            <dd className="text-sm">{signOff.when}</dd>
            <dd className="text-sm text-muted-foreground">{signOff.who}</dd>
          </div>
        ))}
      </dl>
      <details className="text-sm" data-testid="project-rules-label-details">
        <summary className="cursor-pointer rounded-sm text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
          Ticket labels
        </summary>
        <p className="mt-2 text-muted-foreground">
          Each sign-off is added as a label on its ticket.
        </p>
        <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
          {SIGN_OFFS.map((signOff) => (
            <div
              key={signOff.label}
              className="contents"
              data-testid="project-rules-sign-off-label"
            >
              <dt className="text-muted-foreground">{signOff.name}</dt>
              <dd>
                <code className="font-mono text-xs">{signOff.label}</code>
              </dd>
            </div>
          ))}
        </dl>
      </details>
      <ProjectProductApproversSection projectId={projectId} />
      <ProjectReviewersSection projectId={projectId} />
    </RulesSection>
  );
}

function AdvancedRules({ projectName, projectId }: { projectName: string; projectId: string }) {
  const [open, setOpen] = useState(false);
  return (
    <RulesSection title="Advanced" testId="project-rules-advanced">
      <p className="text-sm text-muted-foreground">
        Where new sessions run by default: host, working directory, worktree and agent.
      </p>
      <div>
        <Button
          variant="outline"
          size="sm"
          onClick={() => setOpen(true)}
          data-testid="project-rules-session-defaults"
        >
          <Settings2Icon aria-hidden />
          Session defaults…
        </Button>
      </div>
      <ProjectSettingsDialog
        open={open}
        onOpenChange={setOpen}
        projectId={projectId}
        projectName={projectName}
        defaultsOnly
      />
    </RulesSection>
  );
}

/** The project's Rules tab: mandate, stages, sign-offs, people and session defaults. */
export function ProjectRules({ projectName }: { projectName: string }) {
  const { projectId, projects } = useTicketProject(projectName);
  const info = useServerInfo();
  const stagesEnabled = useTicketStagesEnabled();
  const mandateEnabled = info !== "loading" && info.project_mandate === true;
  const proposals = usePendingMandateProposals(projectId);
  const keys: SectionKey[] = [
    ...(mandateEnabled ? (["mandate"] as const) : []),
    ...(stagesEnabled ? (["stages"] as const) : []),
    "approvals",
    "people",
    "advanced",
  ];
  const selected = useSelectedSection(keys);
  if (projects.isLoading) return <Spinner aria-label="Loading project" />;
  if (projectId === null)
    return (
      <div className="mx-auto w-full max-w-5xl px-1 pt-3">
        <TicketLoadError error={projects.error ?? new Error("Project not found.")} />
      </div>
    );
  const items = keys.map((key) =>
    key === "mandate" && proposals > 0
      ? {
          ...SECTIONS.mandate,
          attention: proposals === 1 ? "1 proposed change" : `${proposals} proposed changes`,
        }
      : SECTIONS[key],
  );
  return (
    <div
      className="@container/rules mx-auto w-full max-w-5xl px-1 pt-2 pb-10 max-sm:px-4"
      data-testid="project-rules"
    >
      <SectionNavLayout
        label="Rules sections"
        items={items}
        selected={selected}
        testId="project-rules-nav"
        // The Rules tab names the page; like Summary, it opens straight onto its sections.
        header={<h1 className="sr-only">How this project works</h1>}
      >
        {selected === "mandate" && <MandateRules projectName={projectName} projectId={projectId} />}
        {selected === "stages" && <StageRules projectName={projectName} projectId={projectId} />}
        {selected === "approvals" && <ApprovalRules projectId={projectId} />}
        {selected === "people" && (
          <RulesSection title="People" testId="project-rules-people">
            <ProjectSharingSection projectId={projectId} />
            <ProjectTransferSection projectId={projectId} />
            <ProjectBoardReadersSection projectId={projectId} />
          </RulesSection>
        )}
        {selected === "advanced" && (
          <AdvancedRules projectName={projectName} projectId={projectId} />
        )}
      </SectionNavLayout>
    </div>
  );
}
