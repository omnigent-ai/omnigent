import { useQuery } from "@tanstack/react-query";
import type { FactoryWorkRules, IdentityPage } from "@/lib/factoryApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { reviewerAssignmentSupported } from "./FactoryTeamDialog";

export const REVIEWER_SETUP_ATTENTION = "Reviewer not set";

function configuredReviewerIds(page: IdentityPage): string[] {
  if (page.reviewer_identity_ids !== undefined) return page.reviewer_identity_ids;
  return page.reviewer_identity_id ? [page.reviewer_identity_id] : [];
}

/** Whether the owner needs to choose how required technical review will be handled. */
export function useReviewerSetupNeeded(
  projectId: string | null,
  owner: boolean,
  workRules: FactoryWorkRules | null | undefined,
): boolean {
  const enabled = projectId !== null && owner;
  const technicalReviewRequired =
    workRules?.approvals?.some(
      (rule) =>
        rule.key === "approved" &&
        rule.enabled &&
        rule.required &&
        !rule.approvers?.members.length &&
        !rule.approvers?.roles.length,
    ) === true;
  const identities = useQuery({
    ...factoryIdentitiesOptions(projectId ?? ""),
    enabled: enabled && technicalReviewRequired,
  });
  const page = identities.data;
  return (
    enabled &&
    technicalReviewRequired &&
    page !== undefined &&
    reviewerAssignmentSupported(page) &&
    configuredReviewerIds(page).length === 0
  );
}
