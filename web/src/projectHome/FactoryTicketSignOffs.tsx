// Formal sign-offs use their own server contract; an ordinary answer never grants one.
import { useEffect, useState } from "react";
import { useQuery, useQueryClient, type UseMutationResult } from "@tanstack/react-query";
import { HandIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getTicketSignOffs,
  writeErrorMessage,
  type FactorySettings,
  type Ticket,
  type TicketApprovalRequirement,
  type TicketSignOffSubmission,
} from "@/lib/factoryApi";
import { readFactorySettings } from "./useFactoryProject";
import { cn } from "@/lib/utils";
import { personLabel } from "./factoryTicketLabels";

const APPROVER_LIST = new Intl.ListFormat("en", { style: "long", type: "disjunction" });

function canApprove(requirement: TicketApprovalRequirement): boolean {
  return requirement.eligible && requirement.action === "approve";
}

function waitingFor(requirement: TicketApprovalRequirement, viewerId: string | null): string {
  if (canApprove(requirement)) {
    if (requirement.status === "unknown") {
      return "The earlier sign-off can’t be verified. You can give a new one.";
    }
    return "You can give this sign-off.";
  }
  if (requirement.status === "unknown") {
    return "Approval status is unavailable.";
  }
  if (requirement.eligible) {
    return "Use the existing approval route for this sign-off.";
  }
  if (viewerId !== null && requirement.authority?.member_ids.includes(viewerId)) {
    return requirement.unavailable_reason
      ? `You are selected, but can’t sign off now: ${requirement.unavailable_reason}`
      : "You are selected, but can’t sign off now.";
  }
  const approvers: string[] = [];
  if (requirement.authority?.owner_included) approvers.push("the project owner");
  if (requirement.authority?.member_ids.length) {
    approvers.push(...requirement.authority.member_ids.map((id) => personLabel(id, viewerId)));
  }
  if (requirement.authority?.project_roles.length) {
    approvers.push(
      ...requirement.authority.project_roles.map((role) =>
        role === "manager" ? "a project Manager" : "a project Editor",
      ),
    );
  }
  return approvers.length > 0
    ? `Waiting for ${APPROVER_LIST.format(approvers)} to give this sign-off.`
    : "Waiting for an eligible approver.";
}

export function FactoryTicketSignOffs({
  projectId,
  ticket,
  viewerId,
  active,
  updating,
  approve,
}: {
  projectId: string;
  ticket: Pick<Ticket, "id" | "last_position">;
  viewerId: string | null;
  active: boolean;
  updating: boolean;
  approve: UseMutationResult<unknown, Error, TicketSignOffSubmission>;
}) {
  const client = useQueryClient();
  const prefix = [...factoryKeys.ticket(projectId, ticket.id), "sign-offs", viewerId];
  const settings = useQuery<FactorySettings>({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    enabled: false,
  });
  const query = useQuery({
    queryKey: [...prefix, ticket.last_position, JSON.stringify(settings.data?.work_rules)],
    queryFn: ({ signal }) => getTicketSignOffs(projectId, ticket.id, signal),
    enabled: active,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const [signedSnapshot, setSignedSnapshot] = useState<string | null>(null);
  const [targetId, setTargetId] = useState("");
  const [targetName, setTargetName] = useState("");
  const [targetRevision, setTargetRevision] = useState("");
  const data = query.data;
  const snapshot = data?.snapshot;
  const ahead = data !== undefined && data.last_position > ticket.last_position;
  useEffect(() => {
    if (ahead) {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticket(projectId, ticket.id),
        exact: true,
      });
    }
  }, [ahead, client, projectId, ticket.id, ticket.last_position]);
  if (!active) return null;
  const requirements = data?.requirements ?? data?.pending ?? [];
  const invalidReferences = data?.invalid_references ?? [];
  const blockers = requirements.filter((requirement) => requirement.status !== "satisfied");
  const viewerCanAct = blockers.some(canApprove);
  const knownPending = blockers.some((requirement) => requirement.status !== "unknown");
  const attention = !query.isError && (blockers.length > 0 || invalidReferences.length > 0);
  const unavailableWithoutRequirements =
    data?.satisfied === false &&
    data.policy_state !== "explicit_empty" &&
    blockers.length === 0 &&
    invalidReferences.length === 0;
  const attentionTitle = viewerCanAct
    ? "Your sign-off is needed"
    : knownPending
      ? "Sign-offs are needed"
      : "Sign-offs need attention";
  const ready =
    data !== undefined &&
    data.last_position === ticket.last_position &&
    !query.isError &&
    !query.isFetching &&
    !updating &&
    signedSnapshot !== data.snapshot;
  if (query.isPending)
    return (
      <p role="status" className="text-sm text-muted-foreground">
        Loading sign-offs…
      </p>
    );
  if (
    !query.isError &&
    requirements.length === 0 &&
    data?.satisfied !== false &&
    invalidReferences.length === 0 &&
    data?.stored_commits.length === 0 &&
    !data.grants?.length &&
    !data.policy_state &&
    !data.can_register_target &&
    !approve.isSuccess
  )
    return null;
  return (
    <section
      aria-label={attention ? attentionTitle : "Formal sign-offs"}
      aria-busy={query.isFetching || undefined}
      data-testid={attention ? "factory-ticket-signoff-attention" : undefined}
      className={cn(
        "flex flex-col gap-3 rounded-lg border p-3 text-sm",
        attention && "border-brand-accent/50 bg-brand-accent/[0.06] dark:bg-brand-accent/10",
      )}
    >
      <p className={cn("flex items-start gap-2 font-semibold", attention && "text-brand-accent")}>
        {attention && <HandIcon aria-hidden className="mt-0.5 size-4 shrink-0" />}
        {attention ? attentionTitle : "Sign-offs"}
      </p>
      {query.isFetching && (
        <p role="status" className="text-muted-foreground">
          Refreshing sign-offs…
        </p>
      )}
      {!query.isError && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={query.isFetching}
          onClick={() => void query.refetch()}
        >
          Reload sign-offs
        </Button>
      )}
      {query.isError ? (
        <div role="alert">
          <p>Sign-offs unavailable. {writeErrorMessage(query.error)}</p>
          <Button type="button" size="sm" variant="outline" onClick={() => void query.refetch()}>
            Reload sign-offs
          </Button>
        </div>
      ) : (
        <>
          {data?.policy_state === "explicit_empty" && (
            <p>The owner chose no approval requirements.</p>
          )}
          {data?.satisfied === true && requirements.length > 0 && (
            <p>All required sign-offs are satisfied.</p>
          )}
          {data?.policy_state === "configured" &&
            requirements.length === 0 &&
            invalidReferences.length === 0 &&
            data.satisfied !== false && (
              <p>No configured approval requirements apply to this ticket.</p>
            )}
          {invalidReferences.map((approvalId) => (
            <div key={approvalId} className="space-y-1">
              <p className="font-medium">Missing approval type: {approvalId}</p>
              <p className="text-xs text-muted-foreground">
                The project owner needs to repair the approval policy.
              </p>
            </div>
          ))}
          {unavailableWithoutRequirements && (
            <p role="status">
              Approval requirement status is unavailable. Reload sign-offs for current details.
            </p>
          )}
          {requirements.map((requirement) => (
            <div
              key={`${requirement.key}:${requirement.target_id ?? "ticket"}`}
              className="flex flex-wrap items-center justify-between gap-2"
            >
              <div>
                <p>
                  {requirement.name ?? requirement.key} · {requirement.status ?? "pending"}
                </p>
                {requirement.status !== "satisfied" && (
                  <p className="text-xs font-medium">{waitingFor(requirement, viewerId)}</p>
                )}
                <p className="text-xs text-muted-foreground">
                  {requirement.scope === "ticket"
                    ? "Applies to this ticket, without accepting a pull request commit."
                    : requirement.scope === "deliverable_revision"
                      ? `Deliverable ${requirement.target_id ?? "not registered"}; revision ${requirement.revision ?? "unavailable"}.`
                      : "Requires a verified commit."}
                  {requirement.unavailable_reason && ` ${requirement.unavailable_reason}`}
                </p>
                {requirement.giver && (
                  <p className="text-xs">
                    Approved by {requirement.giver}
                    {requirement.given_at
                      ? ` at ${new Date(requirement.given_at * 1000).toLocaleString()}`
                      : ""}
                    .
                  </p>
                )}
                {requirement.reasons?.map((reason) => (
                  <p key={reason} className="text-xs text-muted-foreground">
                    {reason}
                  </p>
                ))}
                {requirement.authority && (
                  <p className="text-xs text-muted-foreground">
                    Project owner {requirement.authority.owner_included ? "included" : "excluded"}.
                    {requirement.authority.member_ids.length > 0 &&
                      ` Named members: ${requirement.authority.member_ids.join(", ")}.`}
                    {requirement.authority.project_roles.length > 0 &&
                      ` Exact project roles (excluding owner): ${requirement.authority.project_roles.join(", ")}.`}
                  </p>
                )}
              </div>
              {snapshot !== undefined && canApprove(requirement) && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!ready || approve.isPending}
                  onClick={() =>
                    approve.mutate(
                      {
                        key: requirement.key,
                        ...(requirement.target_id ? { target_id: requirement.target_id } : {}),
                        snapshot,
                      },
                      {
                        onSuccess: () => setSignedSnapshot(snapshot),
                        onError: () => {
                          void client.invalidateQueries({ queryKey: prefix });
                        },
                      },
                    )
                  }
                >
                  Give {requirement.name ?? requirement.key}
                </Button>
              )}
            </div>
          ))}
          {data?.grants?.map((grant) => (
            <div key={grant.id} className="space-y-1">
              <p className="text-xs">
                Recorded {grant.approval_id}
                {grant.target_id ? ` for ${grant.target_id}` : ""} grant by {grant.signer_id}
                {grant.revoked ? " · withdrawn" : ""}.
              </p>
              {!grant.revoked && (grant.signer_id === viewerId || data.can_withdraw_grants) && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!ready || approve.isPending}
                  onClick={() =>
                    approve.mutate(
                      { action: "revoke", grant_id: grant.id, snapshot: data.snapshot },
                      {
                        onError: () => {
                          void client.invalidateQueries({ queryKey: prefix });
                        },
                      },
                    )
                  }
                >
                  Withdraw {grant.approval_id}
                  {grant.target_id ? ` for ${grant.target_id}` : ""} by {grant.signer_id}
                </Button>
              )}
            </div>
          ))}
          {data?.can_register_target && (
            <form
              className="flex flex-col gap-2 border-t pt-2"
              onSubmit={(event) => {
                event.preventDefault();
                approve.mutate(
                  {
                    action: "register_target",
                    target_id: targetId,
                    target_name: targetName,
                    revision: targetRevision,
                    snapshot: data.snapshot,
                  },
                  {
                    onError: () => {
                      void client.invalidateQueries({ queryKey: prefix });
                    },
                  },
                );
              }}
            >
              <p className="text-sm font-medium">Register a deliverable revision</p>
              <p className="text-xs text-muted-foreground">
                This records the revision you name. It does not verify a repository head or fetch a
                URL.
              </p>
              <label className="text-xs">
                Deliverable ID
                <input
                  className="block w-full rounded border px-2 py-1"
                  value={targetId}
                  maxLength={64}
                  required
                  onChange={(event) => setTargetId(event.target.value)}
                />
              </label>
              <label className="text-xs">
                Deliverable name
                <input
                  className="block w-full rounded border px-2 py-1"
                  value={targetName}
                  maxLength={80}
                  required
                  onChange={(event) => setTargetName(event.target.value)}
                />
              </label>
              <label className="text-xs">
                Revision
                <input
                  className="block w-full rounded border px-2 py-1"
                  value={targetRevision}
                  maxLength={256}
                  required
                  onChange={(event) => setTargetRevision(event.target.value)}
                />
              </label>
              <Button
                type="submit"
                size="sm"
                variant="outline"
                disabled={!ready || approve.isPending}
              >
                Register revision
              </Button>
            </form>
          )}
          {data?.stored_commits.map((stored) => (
            <p key={stored.key} className="break-all text-xs text-muted-foreground">
              {stored.key} names <code>{stored.sha}</code>. Current pull request head not verified.
            </p>
          ))}
        </>
      )}
      {approve.isSuccess && (
        <p role="status">
          {approve.variables?.action === "revoke"
            ? "Grant withdrawn."
            : approve.variables?.action === "register_target"
              ? "Revision registered."
              : "Sign-off recorded."}
        </p>
      )}
      {approve.isError && (
        <p role="alert" className="text-destructive">
          {writeErrorMessage(approve.error)}
        </p>
      )}
    </section>
  );
}
