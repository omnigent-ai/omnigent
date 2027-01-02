import type { ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ScrollTextIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  acceptWorkRulesProposal,
  dismissWorkRulesProposal,
  factoryKeys,
  getWorkRulesProposalState,
  writeErrorMessage,
  type WorkRulesProposalStatus,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { creatorControlsFor } from "@/projectHome/useFactoryProject";
import { teamAccess } from "@/projectHome/FactoryTeamDialog";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";
import { useFenceCardProject } from "./useFenceCardProject";

type PendingProposal = Extract<WorkRulesProposalStatus, { state: "pending" }>;

function pendingProposal(data: WorkRulesProposalStatus | undefined): PendingProposal | null {
  return data?.state === "pending" ? data : null;
}

/** An approval change is read from its project, never from the agent's reply text. */
export function WorkRulesProposalCard({
  proposalId,
  fallback,
}: {
  proposalId: string;
  fallback: ReactNode;
}) {
  const project = useFenceCardProject();
  const projectId = project.projectId;
  const enabled =
    projectId !== null &&
    project.settings.data?.enabled === true &&
    project.settings.data?.beta_available === true;
  const queryClient = useQueryClient();
  const queryKey = ["factory", projectId, "work-rules-proposal", proposalId];
  const status = useQuery({
    queryKey,
    queryFn: () => getWorkRulesProposalState(projectId!, proposalId),
    enabled,
    staleTime: 30_000,
    refetchOnWindowFocus: true,
  });
  const resolve = useMutation({
    mutationFn: (accept: boolean): Promise<unknown> =>
      accept
        ? acceptWorkRulesProposal(projectId!, proposalId)
        : dismissWorkRulesProposal(projectId!, proposalId),
    onSettled: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey }),
        queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId!) }),
      ]);
    },
  });
  if (!enabled && !project.loading) return fallback;
  const creatorControls = creatorControlsFor(project.settings.data, project.owner);
  const canManage = teamAccess(
    project.owner,
    project.settings.data?.permission_level ?? 0,
  ).canManage;
  const data =
    status.error instanceof ApiError && status.error.status === 404 ? undefined : status.data;
  const pending = pendingProposal(data);
  return (
    <section
      aria-label="Work rules proposal"
      className={cn(
        "not-prose my-1 flex flex-col gap-2 rounded-md border border-border bg-muted/30 px-3 py-2 text-sm",
        TOOL_SURFACE_WIDTH_CLASS,
      )}
    >
      <div className="flex items-center gap-1.5 font-medium">
        <ScrollTextIcon className="size-3.5 text-muted-foreground" aria-hidden />
        {creatorControls
          ? "Work rules change for your approval"
          : "Work rules change for the project owner or a Manager to approve"}
      </div>
      {status.isLoading || project.loading ? <p>Loading…</p> : null}
      {status.error && (
        <p role="alert">
          {status.error instanceof ApiError && status.error.status === 404
            ? "This proposal is unavailable."
            : writeErrorMessage(status.error)}
        </p>
      )}
      {pending && (
        <>
          <p className="font-medium">
            {creatorControls
              ? "Needs your acceptance because"
              : "Needs the project owner or a Manager to accept because"}
          </p>
          <ul className="list-disc pl-5">
            {pending.reasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
          {(pending.changes?.length ?? 0) > 0 && (
            <>
              <p className="font-medium">What it changes</p>
              <ul className="list-disc pl-5">
                {pending.changes?.map((change) => (
                  <li key={change}>{change}</li>
                ))}
              </ul>
            </>
          )}
          {pending.stale && <p>This change is out of date. Ask the Lead to propose it again.</p>}
          {!creatorControls && (
            <p className="text-muted-foreground">
              Waiting for the project owner or a Manager to accept
            </p>
          )}
          {(canManage || creatorControls) && (
            <div className="flex justify-end gap-1">
              {canManage && (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={resolve.isPending}
                  onClick={() => resolve.mutate(false)}
                >
                  Dismiss
                </Button>
              )}
              {creatorControls && (
                <Button
                  size="sm"
                  disabled={pending.stale || resolve.isPending}
                  onClick={() => resolve.mutate(true)}
                >
                  Accept
                </Button>
              )}
            </div>
          )}
        </>
      )}
      {data?.state === "accepted" && <p>Accepted</p>}
      {data?.state === "dismissed" && <p>Dismissed</p>}
      {data?.state === "replaced" && <p>Replaced by a newer proposal</p>}
      {resolve.error && <p role="alert">{writeErrorMessage(resolve.error)}</p>}
    </section>
  );
}
