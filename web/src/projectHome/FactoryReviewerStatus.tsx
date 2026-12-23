import { useQuery } from "@tanstack/react-query";
import type { IdentityPage } from "@/lib/factoryApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { reviewerAssignmentSupported } from "./FactoryTeamDialog";

export const REVIEWER_SETUP_ATTENTION = "Reviewer not set";

function configuredReviewerIds(page: IdentityPage): string[] {
  if (page.reviewer_identity_ids !== undefined) return page.reviewer_identity_ids;
  return page.reviewer_identity_id ? [page.reviewer_identity_id] : [];
}

/** Whether the owner needs to choose a reviewer for the project’s review stage. */
export function useReviewerSetupNeeded(
  projectId: string | null,
  owner: boolean,
  reviewStage: string | null | undefined,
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
    page !== undefined &&
    reviewerAssignmentSupported(page) &&
    configuredReviewerIds(page).length === 0
  );
}
