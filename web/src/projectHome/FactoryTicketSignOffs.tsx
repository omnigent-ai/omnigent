// Formal sign-offs use their own server contract; an ordinary answer never grants one.
import { useEffect, useState, type ReactNode } from "react";
import { useQuery, useQueryClient, type UseMutationResult } from "@tanstack/react-query";
import { TicketAttentionCard } from "./FactoryTicketDecisionPanel";
import { readFactorySettings } from "./useFactoryProject";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import {
  describeApprovers,
  factoryKeys,
  getTicketSignOffs,
  writeErrorMessage,
  type Ticket,
  type TicketSignOffSubmission,
  type TicketSignOffs,
} from "@/lib/factoryApi";

function signable(requirement: TicketSignOffs["pending"][number]): boolean {
  return requirement.eligible && requirement.action === "approve";
}

// Deprecated pending-only response actions; remove in 0.30.0.
function legacySignable(requirement: TicketSignOffs["pending"][number]): boolean {
  return (
    signable(requirement) &&
    (/^(product-ok|risk-ok|[0-9a-f]{32})$/.test(requirement.id) || "approvers" in requirement)
  );
}

export function FactoryTicketSignOffs({
  projectId,
  ticket,
  viewerId,
  active,
  updating,
  approve,
  renderAsk,
}: {
  projectId: string;
  ticket: Pick<Ticket, "id" | "last_position">;
  viewerId: string | null;
  active: boolean;
  updating: boolean;
  approve: UseMutationResult<unknown, Error, TicketSignOffSubmission>;
  /** Render the sign-off ask, sharing its card with pending formal sign-off rows. */
  renderAsk?: (pending?: ReactNode, hasSignableApproval?: boolean) => ReactNode;
}) {
  const client = useQueryClient();
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    enabled: false,
  });
  const prefix = [
    ...factoryKeys.ticket(projectId, ticket.id),
    "sign-offs",
    viewerId,
    settings.data?.work_rules,
  ];
  const query = useQuery({
    queryKey: [...prefix, ticket.last_position],
    queryFn: ({ signal }) => getTicketSignOffs(projectId, ticket.id, signal),
    enabled: active,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const [signedSnapshot, setSignedSnapshot] = useState<string | null>(null);
  const [commitInput, setCommitInput] = useState<{ snapshot: string; id: string; sha: string }>();
  const data = query.data;
  const ahead = data !== undefined && data.last_position > ticket.last_position;
  useEffect(() => {
    if (ahead) {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticket.id),
        exact: true,
      });
    }
  }, [ahead, client, projectId, ticket.id, ticket.last_position]);
  if (!active) return renderAsk?.() ?? null;
  const ready =
    data !== undefined &&
    data.last_position === ticket.last_position &&
    !query.isError &&
    !query.isFetching &&
    !updating &&
    signedSnapshot !== data.snapshot;
  if (query.isPending)
    return (
      <>
        {renderAsk?.()}
        <p role="status" className="text-sm text-muted-foreground">
          Loading sign-offs…
        </p>
      </>
    );
  if (
    !query.isError &&
    !data?.approvals?.length &&
    data?.pending.length === 0 &&
    (data.approvals !== undefined || data.stored_commits.length === 0) &&
    !approve.isSuccess
  )
    return renderAsk?.() ?? null;
  const body = (
    <>
      {query.isError ? (
        <div role="alert">
          <p>Sign-offs unavailable. {writeErrorMessage(query.error)}</p>
          <Button type="button" size="sm" variant="outline" onClick={() => void query.refetch()}>
            Reload sign-offs
          </Button>
        </div>
      ) : data?.approvals ? (
        data.approvals.map((row) => {
          const commit = data.stored_commits.find((stored) => stored.id === row.id);
          const needsCommit = row.scope === "commit" && row.action === "approve";
          const sha =
            commitInput?.snapshot === data.snapshot && commitInput.id === row.id
              ? commitInput.sha
              : "";
          return (
            <div key={row.id} className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 break-words">
                <strong>{row.name}</strong>
                {(commit || row.recorded || row.required !== false) && (
                  <> · {commit ? "Commit recorded" : row.recorded ? "Approved" : "Pending"}</>
                )}
                {row.approvers && (
                  <p className="text-xs text-muted-foreground">
                    Approvers · {describeApprovers(row.approvers)}
                  </p>
                )}
                {row.recorded && row.approvers && (
                  <p>Approved by {row.approved_by ?? "Project owner"}</p>
                )}
                {needsCommit && (
                  <Input
                    aria-label={row.name + " commit SHA"}
                    placeholder="Full commit SHA"
                    value={sha}
                    onChange={(event) =>
                      setCommitInput({
                        snapshot: data.snapshot,
                        id: row.id,
                        sha: event.target.value.trim(),
                      })
                    }
                  />
                )}
                <p className="text-xs text-muted-foreground">
                  {!row.applies
                    ? "No longer applies"
                    : row.required === false
                      ? "Informational"
                      : row.ask_at === "start"
                        ? row.stages.length
                          ? "Before starting this stage"
                          : "Before starting"
                        : row.stages.length
                          ? "Before leaving this stage"
                          : "Before completing"}
                  {commit ? (
                    <span className="break-all">
                      {" "}
                      · <code>{commit.sha}</code> · Current head unverified
                    </span>
                  ) : (
                    row.unavailable_reason && " · " + row.unavailable_reason
                  )}
                </p>
              </div>
              {row.action && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={
                    !ready || approve.isPending || (needsCommit && !/^[a-f0-9]{40}$/.test(sha))
                  }
                  aria-label={`${row.action === "withdraw" ? "Withdraw" : "Approve"} ${row.name}`}
                  onClick={() =>
                    approve.mutate(
                      {
                        id: row.id,
                        ...(needsCommit ? { sha } : {}),
                        snapshot: data.snapshot,
                        ...(row.action === "withdraw" ? { withdraw: true } : {}),
                      },
                      {
                        onSuccess: () => setSignedSnapshot(data.snapshot),
                        onError: () => {
                          void client.invalidateQueries({ queryKey: prefix });
                        },
                      },
                    )
                  }
                >
                  {row.action === "withdraw" ? "Withdraw" : "Approve"}
                </Button>
              )}
            </div>
          );
        })
      ) : (
        <>
          {data?.pending.map((requirement) => (
            <div key={requirement.id} className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <p>{requirement.id} · pending</p>
                <p className="text-xs text-muted-foreground">
                  {requirement.scope === "ticket"
                    ? "Applies to this ticket, without accepting a pull request commit."
                    : "Requires a verified commit."}
                  {requirement.unavailable_reason && ` ${requirement.unavailable_reason}`}
                </p>
              </div>
              {legacySignable(requirement) && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!ready || approve.isPending}
                  onClick={() =>
                    approve.mutate(
                      { id: requirement.id, snapshot: data.snapshot },
                      {
                        onSuccess: () => setSignedSnapshot(data.snapshot),
                        onError: () => {
                          void client.invalidateQueries({ queryKey: prefix });
                        },
                      },
                    )
                  }
                >
                  Give {requirement.id}
                </Button>
              )}
            </div>
          ))}
          {data?.stored_commits.map((stored) => (
            <p key={stored.id} className="break-all text-xs text-muted-foreground">
              {stored.id} names <code>{stored.sha}</code>. Current pull request head not verified.
            </p>
          ))}
        </>
      )}
      {approve.isSuccess && (
        <p role="status">
          {approve.variables?.withdraw ? "Approval withdrawn." : "Sign-off recorded."}
        </p>
      )}
      {approve.isError && (
        <p role="alert" className="text-destructive">
          {writeErrorMessage(approve.error)}
        </p>
      )}
    </>
  );
  // Only pending requirements in a successful read block; stored SHAs, results and errors don't.
  if (!query.isError && data?.pending.length) {
    const hasSignableApproval = data.pending.some(data.approvals ? signable : legacySignable);
    if (renderAsk) return renderAsk(body, hasSignableApproval);
    return (
      <TicketAttentionCard
        title={hasSignableApproval ? "Your sign-off is needed" : "Sign-offs are needed"}
        className="text-sm"
      >
        {body}
      </TicketAttentionCard>
    );
  }
  return (
    <>
      {renderAsk?.()}
      <section
        aria-label={data?.approvals ? "Approvals" : "Formal sign-offs"}
        className="flex flex-col gap-2 rounded-md border p-3 text-sm"
      >
        <p className="font-medium">{data?.approvals ? "Approvals" : "Sign-offs"}</p>
        {body}
      </section>
    </>
  );
}
