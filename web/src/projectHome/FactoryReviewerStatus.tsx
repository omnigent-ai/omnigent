import { useQuery } from "@tanstack/react-query";
import { factoryKeys, type IdentityPage } from "@/lib/factoryApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { reviewerAssignmentSupported } from "./FactoryTeamDialog";
import { readFactorySettings } from "./useFactoryProject";

function configuredReviewerIds(page: IdentityPage): string[] {
  if (page.reviewer_identity_ids !== undefined) return page.reviewer_identity_ids;
  return page.reviewer_identity_id ? [page.reviewer_identity_id] : [];
}

/** Whether the owner needs to choose how required technical review will be handled. */
export function useReviewerSetupNeeded(projectId: string | null, owner: boolean): boolean {
  const enabled = projectId !== null && owner;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled,
    staleTime: 30_000,
  });
  const technicalReviewRequired =
    settings.data?.work_rules?.approvals?.some(
      (rule) => rule.key === "approved" && rule.enabled && rule.required,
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
