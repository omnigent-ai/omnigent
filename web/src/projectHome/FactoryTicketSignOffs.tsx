// Formal sign-offs use their own server contract; an ordinary answer never grants one.
import { useEffect, useState } from "react";
import { useQuery, useQueryClient, type UseMutationResult } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getTicketSignOffs,
  writeErrorMessage,
  type FactorySettings,
  type Ticket,
  type TicketSignOffSubmission,
} from "@/lib/factoryApi";
import { readFactorySettings } from "./useFactoryProject";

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
    data?.pending.length === 0 &&
    data.stored_commits.length === 0 &&
    !data.grants?.length &&
    !data.policy_state &&
    !data.can_register_target &&
    !approve.isSuccess
  )
    return null;
  return (
    <section
      aria-label="Formal sign-offs"
      className="flex flex-col gap-2 rounded-md border p-3 text-sm"
    >
      <p className="font-medium">Sign-offs</p>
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
          {data?.policy_state === "configured" && data.pending.length === 0 && (
            <p>No configured approval requirements apply to this ticket.</p>
          )}
          {data?.pending.map((requirement) => (
            <div
              key={`${requirement.key}:${requirement.target_id ?? "ticket"}`}
              className="flex flex-wrap items-center justify-between gap-2"
            >
              <div>
                <p>
                  {requirement.name ?? requirement.key} · {requirement.status ?? "pending"}
                </p>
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
              {requirement.action === "approve" && requirement.eligible && (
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
                        snapshot: data.snapshot,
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
