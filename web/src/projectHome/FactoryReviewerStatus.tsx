import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  factoryKeys,
  listIdentities,
  setFactoryReviewer,
  setFactoryReviewers,
  writeErrorMessage,
  type IdentityPage,
} from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import {
  REVIEWER_HANDOFF_MISSING_MESSAGE,
  reviewerAssignmentSupported,
  reviewerEmptyStateText,
  useTeamCache,
} from "./FactoryTeamDialog";

function configuredReviewerIds(page: IdentityPage): string[] {
  if (page.reviewer_identity_ids !== undefined) return page.reviewer_identity_ids;
  return page.reviewer_identity_id ? [page.reviewer_identity_id] : [];
}

export function hasReviewWorkflow(reviewStage: string | null | undefined): boolean {
  return reviewStage !== null && reviewStage !== undefined;
}

function configuredReviewerText(identityIds: string[], names: string[]): string {
  return `${identityIds.length === 1 ? "Reviewer" : "Reviewers"}: ${names.join(", ")}`;
}

/** The configured review authority, with an optional owner-only repair control. */
export function FactoryReviewerStatus({
  projectId,
  owner,
  repair = false,
  reviewWorkflow = false,
  label,
  compact = false,
  fetchIdentities = true,
  warningOnly = false,
}: {
  projectId: string;
  owner: boolean;
  repair?: boolean;
  reviewWorkflow?: boolean;
  label: string;
  compact?: boolean;
  fetchIdentities?: boolean;
  /** Shows nothing unless the review workflow has no reviewer. */
  warningOnly?: boolean;
}) {
  const queryClient = useQueryClient();
  const { cacheAssignment, cacheReviewers, refresh } = useTeamCache(projectId);
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
    enabled: fetchIdentities,
  });
  const multipleReviewers = identities.data?.reviewer_identity_ids !== undefined;
  const mutationKey = [
    "factory",
    projectId,
    multipleReviewers ? "reviewers-write" : "reviewer-write",
  ];
  const mutationFilter = { mutationKey, exact: true };
  const busy = useIsMutating(mutationFilter) > 0;
  const choose = useMutation({
    mutationKey,
    mutationFn: (identityId: string) =>
      multipleReviewers
        ? setFactoryReviewers(projectId, [identityId])
        : setFactoryReviewer(projectId, identityId),
    onSuccess: async (assigned) => {
      if ("identity_ids" in assigned && Array.isArray(assigned.identity_ids)) {
        cacheReviewers(assigned.identity_ids);
      } else cacheAssignment("reviewer", assigned.identity_id);
      await refresh();
    },
  });
  const page = identities.data;
  const supported = reviewerAssignmentSupported(page);
  const identityIds = page && supported ? configuredReviewerIds(page) : [];
  const names = identityIds.map(
    (id) => page?.data.find((identity) => identity.id === id)?.name ?? id,
  );
  const available = page?.data.filter((identity) => !identity.retired) ?? [];
  const missing = reviewWorkflow && page !== undefined && supported && identityIds.length === 0;
  if (warningOnly && !missing) return null;

  if (!fetchIdentities && page === undefined) {
    return (
      <section
        aria-label={label}
        className={cn(
          "flex text-sm",
          compact ? "items-center gap-2" : "flex-col gap-1 rounded-md border p-3",
        )}
      >
        <span className="font-medium">{label}</span>
        <span className="text-muted-foreground">Reviewer details in Team</span>
      </section>
    );
  }

  if (identities.isPending) {
    return (
      <section aria-label={label} className="flex items-center gap-2 text-sm">
        <span className="font-medium">{label}</span>
        <Spinner className="size-4" aria-label={`Loading ${label.toLowerCase()}`} />
      </section>
    );
  }
  if (identities.isError && page === undefined) {
    return (
      <section aria-label={label} className="flex items-center gap-2 text-sm">
        <span className="font-medium">{label}</span>
        <span className="text-muted-foreground">Reviewer status unavailable</span>
        <Button type="button" size="sm" variant="outline" onClick={() => void identities.refetch()}>
          Try again
        </Button>
      </section>
    );
  }
  if (!page || !supported) return null;

  return (
    <section
      aria-label={label}
      className={cn(
        "flex text-sm",
        compact ? "items-center gap-2" : "flex-col gap-1 rounded-md border p-3",
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{label}</span>
        <span
          className={
            reviewWorkflow && identityIds.length === 0
              ? "text-amber-700 dark:text-amber-300"
              : undefined
          }
        >
          {identityIds.length === 0
            ? reviewerEmptyStateText(reviewWorkflow)
            : configuredReviewerText(identityIds, names)}
        </span>
      </div>
      {reviewWorkflow && identityIds.length === 0 && (
        <p className="text-muted-foreground">{REVIEWER_HANDOFF_MISSING_MESSAGE}</p>
      )}
      {fetchIdentities && identities.isError && (
        <div className="flex flex-wrap items-center gap-2" role="alert">
          <span className="text-muted-foreground">Reviewer details may be out of date.</span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => void identities.refetch()}
          >
            Try again
          </Button>
        </div>
      )}
      {reviewWorkflow && repair && owner && identityIds.length === 0 && available.length > 0 && (
        <label className="flex flex-col gap-1">
          Choose an existing role
          <select
            aria-label="Choose reviewer"
            className="rounded-md border bg-background p-2"
            value=""
            disabled={busy}
            onChange={(event) => {
              if (event.target.value && queryClient.isMutating(mutationFilter) === 0) {
                choose.mutate(event.target.value);
              }
            }}
          >
            <option value="">Choose reviewer…</option>
            {available.map((identity) => (
              <option key={identity.id} value={identity.id}>
                {identity.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {choose.isError && (
        <p role="alert" className="text-destructive">
          {writeErrorMessage(choose.error)}
        </p>
      )}
    </section>
  );
}
