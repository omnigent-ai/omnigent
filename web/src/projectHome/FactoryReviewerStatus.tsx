import { useQuery } from "@tanstack/react-query";
import type { FactorySettings, IdentityPage } from "@/lib/factoryApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { projectNeedsSetup } from "./FactorySetupProject";
import { reviewerAssignmentSupported } from "./FactoryTeamDialog";

export const REVIEWER_SETUP_ATTENTION = "Reviewer not set";

/**
 * The review stage's name: `null` when the project has none, `undefined` when an older
 * server omits it.
 */
export function resolveReviewStageName(
  settings: Pick<FactorySettings, "review_stage" | "stages">,
): string | null | undefined {
  if (settings.review_stage === undefined) return undefined;
  return settings.stages.stages.find((stage) => stage.id === settings.review_stage)?.name ?? null;
}

function configuredReviewerIds(page: IdentityPage): string[] {
  if (page.reviewer_identity_ids !== undefined) return page.reviewer_identity_ids;
  return page.reviewer_identity_id ? [page.reviewer_identity_id] : [];
}

/**
 * Whether the owner needs to choose a reviewer for the project’s review stage. A project
 * still being set up, and one whose settings (*mandate*) haven't loaded, needs none yet.
 */
export function useReviewerSetupNeeded(
  projectId: string | null,
  owner: boolean,
  reviewStage: string | null | undefined,
  mandate: string | undefined,
): boolean {
  const enabled = projectId !== null && owner;
  const hasReviewStage = typeof reviewStage === "string" && reviewStage !== "";
  const identities = useQuery({
    ...factoryIdentitiesOptions(projectId ?? ""),
    enabled: enabled && hasReviewStage,
  });
  const page = identities.data;
  return (
    enabled &&
    hasReviewStage &&
    mandate !== undefined &&
    page !== undefined &&
    !projectNeedsSetup(mandate, page.data) &&
    reviewerAssignmentSupported(page) &&
    configuredReviewerIds(page).length === 0
  );
}
