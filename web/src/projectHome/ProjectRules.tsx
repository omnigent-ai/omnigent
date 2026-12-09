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
import { type ReactNode, useEffect, useState } from "react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import { useViewerId } from "@/hooks/useViewerId";
import { isCancelledStage, type TicketStage } from "@/lib/projectTicketsApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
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
import { MANDATE_REVIEW_PARAM } from "./projectHomeNavigation";
import { type SectionNavItem, SectionNavLayout, useSelectedSection } from "./SectionNav";
import { SummarySectionHeader } from "./SummarySectionHeader";
import { TicketLoadError } from "./TicketControls";
import { TicketStageIcon } from "./TicketStageAppearance";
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
  approvals: {
    key: "approvals",
    label: "Who approves what",
    icon: BadgeCheckIcon,
    dividerAfter: true,
  },
  people: { key: "people", label: "Ownership & access", icon: UsersIcon },
  advanced: { key: "advanced", label: "Advanced", icon: Settings2Icon },
};

const RULES_CARD = "rounded-[16px] border border-border/60 bg-background p-3 shadow-sm";
const SETTINGS_CARDS =
  "space-y-4 [&>section]:gap-3 [&>section]:rounded-[16px] [&>section]:border [&>section]:border-border/60 [&>section]:bg-background [&>section]:p-3 [&>section]:shadow-sm [&_h3]:text-sm [&_code]:text-sm [&_.text-xs]:text-sm";

function RulesSection({
  title,
  about,
  action,
  children,
  testId,
}: {
  title: string;
  about?: string;
  action?: ReactNode;
  children: ReactNode;
  testId: string;
}) {
  return (
    <section aria-label={title} data-testid={testId}>
      <SummarySectionHeader title={title} about={about} actions={action} />
      <div className="space-y-4 text-sm">{children}</div>
    </section>
  );
}

function MandateRules({ projectName, projectId }: { projectName: string; projectId: string }) {
  const project = useProjectMandate(projectId);
  const viewerId = useViewerId();
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  // A review link (the owner's Inbox card, the Lead's message) opens the proposals at once.
  const reviewLink = searchParams.get(MANDATE_REVIEW_PARAM) === "1";
  const [open, setOpen] = useState(reviewLink);
  useEffect(() => {
    if (reviewLink) setOpen(true);
  }, [reviewLink]);
  const close = () => {
    setOpen(false);
    if (!reviewLink) return;
    const next = new URLSearchParams(searchParams);
    next.delete(MANDATE_REVIEW_PARAM);
    replaceSearchParams(next);
  };
  const canEdit = canEditMandate(project.data, viewerId);
  const mandate = (project.data?.mandate ?? "").trim();
  const pending = project.data?.mandate_proposals?.length ?? 0;
  return (
    <RulesSection
      title="Mandate"
      about="Bounds every agent in the project follows, including the Lead and its workers. Agents can propose changes; the owner or a product approver can approve them."
      testId="project-rules-mandate"
      action={
        <Button
          variant="outline"
          size="sm"
          onClick={() => setOpen(true)}
          data-testid="project-rules-mandate-open"
        >
          {canEdit ? <PencilIcon aria-hidden /> : <EyeIcon aria-hidden />}
          {canEdit ? (mandate ? "Edit mandate" : "Write mandate") : "View"}
        </Button>
      }
    >
      {pending > 0 &&
        (canEdit ? (
          <div
            className="flex items-center gap-3 rounded-[16px] border border-brand-accent/30 bg-brand-accent/5 p-3"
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
          <p
            className={`${RULES_CARD} text-sm font-medium`}
            data-testid="project-rules-mandate-pending"
          >
            {pending === 1 ? "1 proposed change" : `${pending} proposed changes`} waiting for the
            owner or a product approver.
          </p>
        ))}
      {project.isPending ? (
        <Spinner aria-label="Loading mandate" />
      ) : mandate ? (
        <div className={RULES_CARD}>
          <div className="mb-4 flex items-center gap-2">
            <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
              <FileTextIcon aria-hidden className="size-4" />
            </span>
            <h3 className="text-sm font-medium">Agent instructions</h3>
          </div>
          <TicketMarkdown className="text-sm leading-relaxed">{mandate}</TicketMarkdown>
        </div>
      ) : (
        <p className="rounded-[16px] border border-dashed border-border/60 bg-background p-3 text-sm text-muted-foreground">
          No mandate yet.
        </p>
      )}
      <p className="text-sm text-muted-foreground">
        {canEdit
          ? "You can change the mandate."
          : "Only the owner or a product approver can change it; agents can only propose changes."}
      </p>
      {open && <ProjectMandateDialog projectName={projectName} onClose={close} />}
    </RulesSection>
  );
}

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
      about="The board’s columns, in order. Tickets start in the first stage. Moving into an end stage finishes a ticket; only Done outcomes count as delivered. Agents follow each stage’s instructions."
      testId="project-rules-stages"
      action={
        stages.supported &&
        canEdit && (
          <Button
            variant="outline"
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
      {reviewerUnreachable && (
        <Alert className="rounded-[16px] p-3" data-testid="project-rules-review-warning">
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
      <ol className="divide-y divide-border/60 overflow-hidden rounded-[16px] border border-border/60 bg-background shadow-sm">
        {(stages.data?.stages ?? []).map((stage, index) => (
          <li
            key={stage.id}
            className="grid grid-cols-[2.25rem_minmax(0,1fr)] items-start gap-x-3 gap-y-2 p-3"
            data-testid="project-rules-stage"
          >
            <span
              aria-hidden
              className="row-span-2 flex size-9 items-center justify-center rounded-xl bg-muted/20"
            >
              <TicketStageIcon stage={stage} className="size-4" />
            </span>
            <p className="flex min-h-9 flex-wrap items-center gap-2 text-sm font-medium">
              <span className="sr-only">{index + 1}. </span>
              {stage.name}
              {stage.is_complete && <Badge variant="secondary">{endStageTag(stage)}</Badge>}
              {stage.id === reviewStageId && (
                <Badge
                  variant="secondary"
                  title="Tickets moved here go to the project's Reviewer"
                  data-testid="project-rules-review-stage"
                >
                  Review stage
                </Badge>
              )}
            </p>
            <div className="col-start-2 min-w-0">
              {stage.instructions.trim() ? (
                <TicketMarkdown className="text-sm text-muted-foreground">
                  {stage.instructions}
                </TicketMarkdown>
              ) : (
                <p className="text-sm text-muted-foreground">No instructions</p>
              )}
            </div>
          </li>
        ))}
      </ol>
      {!canEdit && (
        <p className="text-sm text-muted-foreground">
          Only the owner or a product approver can change them.
        </p>
      )}
      {open && (
        <ProjectTicketStagesDialog projectName={projectName} onClose={() => setOpen(false)} />
      )}
    </RulesSection>
  );
}

function ApprovalRules({ projectId }: { projectId: string }) {
  return (
    <RulesSection
      title="Who approves what"
      about="A change lands only once it has every sign-off it needs. The Reviewer gives the review approval; only people can give the others, never agents."
      testId="project-rules-approvals"
    >
      <dl className="grid grid-cols-1 gap-4 @min-[48rem]/rules:grid-cols-2">
        {SIGN_OFFS.map((signOff) => (
          <div
            key={signOff.label}
            className={`${RULES_CARD} flex flex-col gap-3`}
            data-testid="project-rules-sign-off"
          >
            <dt className="flex items-center gap-2 text-sm font-medium">
              <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
                <BadgeCheckIcon aria-hidden className="size-4" />
              </span>
              {signOff.name}
            </dt>
            <dd className="rounded-xl bg-muted/20 p-3 text-sm">{signOff.when}</dd>
            <dd className="mt-auto text-sm text-muted-foreground">{signOff.who}</dd>
          </div>
        ))}
      </dl>
      <details className={`${RULES_CARD} text-sm`} data-testid="project-rules-label-details">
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
                <code className="font-mono text-sm">{signOff.label}</code>
              </dd>
            </div>
          ))}
        </dl>
      </details>
      <div className={SETTINGS_CARDS}>
        <ProjectProductApproversSection projectId={projectId} />
        <ProjectReviewersSection projectId={projectId} />
      </div>
    </RulesSection>
  );
}

function AdvancedRules({ projectName, projectId }: { projectName: string; projectId: string }) {
  const [open, setOpen] = useState(false);
  return (
    <RulesSection
      title="Advanced"
      about="Configure the defaults used when starting new sessions in this project."
      testId="project-rules-advanced"
    >
      <div className={`${RULES_CARD} flex flex-wrap items-center gap-3`}>
        <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
          <Settings2Icon aria-hidden className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          <h3 className="text-sm font-medium">Session defaults</h3>
          <p className="text-sm text-muted-foreground">
            Host, working directory, worktree and agent for new sessions, and when role sessions
            compact or batch their wake-ups.
          </p>
        </div>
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
      <div className="mx-auto w-full max-w-6xl px-1 pt-3">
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
      className="@container/rules mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col overflow-hidden px-1 pt-6 max-sm:px-4"
      data-testid="project-rules"
    >
      <SectionNavLayout
        label="Rules sections"
        items={items}
        selected={selected}
        testId="project-rules-nav"
      >
        {selected === "mandate" && <MandateRules projectName={projectName} projectId={projectId} />}
        {selected === "stages" && <StageRules projectName={projectName} projectId={projectId} />}
        {selected === "approvals" && <ApprovalRules projectId={projectId} />}
        {selected === "people" && (
          <RulesSection title="Ownership & access" testId="project-rules-people">
            <div className={SETTINGS_CARDS}>
              <ProjectSharingSection projectId={projectId} />
              <ProjectBoardReadersSection projectId={projectId} />
              <ProjectTransferSection projectId={projectId} />
            </div>
          </RulesSection>
        )}
        {selected === "advanced" && (
          <AdvancedRules projectName={projectName} projectId={projectId} />
        )}
      </SectionNavLayout>
    </div>
  );
}
