import type { ProjectSummary } from "@/hooks/useConversations";
import {
  MANDATE_REVIEW_PARAM,
  PROJECT_RULES_TAB,
  PROJECT_SECTION_PARAM,
  PROJECT_TAB_PARAM,
  projectHomePath,
} from "./projectHomeNavigation";

/** A project whose mandate proposals wait on the viewer's decision. */
export interface MandateReview {
  projectId: string;
  projectName: string;
  /** How many proposals wait. */
  waiting: number;
  /** When the newest was proposed, in epoch seconds. */
  since: number;
}

/** The projects whose mandate proposals wait on the viewer; the server counts only theirs. */
export function mandateReviews(projects: ProjectSummary[] | undefined): MandateReview[] {
  return (Array.isArray(projects) ? projects : []).flatMap((project) =>
    project.id && (project.mandate_proposals_waiting ?? 0) > 0
      ? [
          {
            projectId: project.id,
            projectName: project.name,
            waiting: project.mandate_proposals_waiting ?? 0,
            since: project.mandate_proposals_since ?? 0,
          },
        ]
      : [],
  );
}

/** The Inbox card's title for a project's waiting proposals. */
export function mandateReviewTitle(review: MandateReview): string {
  return review.waiting === 1
    ? `A change to ${review.projectName}'s mandate is waiting for you`
    : `${review.waiting} changes to ${review.projectName}'s mandate are waiting for you`;
}

/** Rules → Mandate with the project's pending proposals open for review. */
export function mandateReviewPath(projectId: string): string {
  const search = new URLSearchParams({
    [PROJECT_TAB_PARAM]: PROJECT_RULES_TAB,
    [PROJECT_SECTION_PARAM]: "mandate",
    [MANDATE_REVIEW_PARAM]: "1",
  });
  return `${projectHomePath(projectId)}?${search}`;
}
