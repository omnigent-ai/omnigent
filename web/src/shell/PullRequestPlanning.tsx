// The Summary tab's read-only Projects and Milestone sections, below Labels.

import { MilestoneIcon, SquareKanbanIcon } from "lucide-react";
import { cn } from "@/lib/utils";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import type { PullRequestMilestone, PullRequestProject } from "@/hooks/usePullRequests";
import { PULL_REQUEST_CHIP_CLASS, PullRequestSectionHeader } from "./PullRequestSection";

/** A milestone's due date, read in UTC because GitHub stores it as a UTC midnight. */
export function milestoneDueDate(dueOn: string): string | null {
  const due = new Date(dueOn);
  if (Number.isNaN(due.getTime())) return null;
  return due.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

export function PullRequestProjects({ projects }: { projects: PullRequestProject[] }) {
  return (
    <section className="space-y-1.5" aria-labelledby="pull-request-projects-heading">
      <PullRequestSectionHeader id="pull-request-projects-heading" title="Projects" />
      {projects.length === 0 ? (
        <p className="text-ui text-muted-foreground">No projects.</p>
      ) : (
        <ul aria-label="Projects" className="flex flex-wrap gap-1.5">
          {projects.map((project) => (
            <li
              key={`${project.title}\0${project.status ?? ""}`}
              className={cn(PULL_REQUEST_CHIP_CLASS, "rounded-md")}
            >
              <SquareKanbanIcon aria-hidden className="size-3 shrink-0 text-muted-foreground" />
              <span className="min-w-0 truncate font-medium text-foreground">{project.title}</span>
              {project.status && (
                <span className="shrink-0 text-muted-foreground">· {project.status}</span>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function PullRequestMilestoneSection({
  milestone,
}: {
  milestone: PullRequestMilestone | null;
}) {
  const href = milestone?.url ? parseHttpUrl(milestone.url)?.href : undefined;
  const due = milestone?.due_on ? milestoneDueDate(milestone.due_on) : null;
  return (
    <section className="space-y-1.5" aria-labelledby="pull-request-milestone-heading">
      <PullRequestSectionHeader id="pull-request-milestone-heading" title="Milestone" />
      {milestone === null ? (
        <p className="text-ui text-muted-foreground">No milestone.</p>
      ) : (
        <p className="flex min-w-0 items-center gap-1.5 text-ui">
          <MilestoneIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
          {href ? (
            <a
              href={href}
              target="_blank"
              rel="noreferrer"
              className="min-w-0 truncate font-medium text-foreground hover:underline"
            >
              {milestone.title}
            </a>
          ) : (
            <span className="min-w-0 truncate font-medium text-foreground">{milestone.title}</span>
          )}
          {due && <span className="shrink-0 text-muted-foreground">· Due {due}</span>}
        </p>
      )}
    </section>
  );
}
