// Formal sign-offs use their own server contract; an ordinary answer never grants one.
import { useEffect, useState } from "react";
import { useQuery, useQueryClient, type UseMutationResult } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getTicketSignOffs,
  writeErrorMessage,
  type Ticket,
  type TicketSignOffSubmission,
} from "@/lib/factoryApi";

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
  const query = useQuery({
    queryKey: [...prefix, ticket.last_position],
    queryFn: ({ signal }) => getTicketSignOffs(projectId, ticket.id, signal),
    enabled: active,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const [signedSnapshot, setSignedSnapshot] = useState<string | null>(null);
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
    !approve.isSuccess
  )
    return null;
  return (
    <section
      aria-label="Formal sign-offs"
      className="flex flex-col gap-2 rounded-md border p-3 text-sm"
    >
      <p className="font-medium">Sign-offs</p>
      {query.isError ? (
        <div role="alert">
          <p>Sign-offs unavailable. {writeErrorMessage(query.error)}</p>
          <Button type="button" size="sm" variant="outline" onClick={() => void query.refetch()}>
            Reload sign-offs
          </Button>
        </div>
      ) : (
        <>
          {data?.pending.map((requirement) => (
            <div
              key={requirement.key}
              className="flex flex-wrap items-center justify-between gap-2"
            >
              <div>
                <p>{requirement.key} · pending</p>
                <p className="text-xs text-muted-foreground">
                  {requirement.scope === "ticket"
                    ? "Applies to this ticket, without accepting a pull request commit."
                    : "Requires a verified commit."}
                  {requirement.unavailable_reason && ` ${requirement.unavailable_reason}`}
                </p>
              </div>
              {requirement.action === "approve" &&
                requirement.eligible &&
                (requirement.key === "product-ok" || requirement.key === "risk-ok") && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={!ready || approve.isPending}
                    onClick={() =>
                      approve.mutate(
                        {
                          key: requirement.key as "product-ok" | "risk-ok",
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
                    Give {requirement.key}
                  </Button>
                )}
            </div>
          ))}
          {data?.stored_commits.map((stored) => (
            <p key={stored.key} className="break-all text-xs text-muted-foreground">
              {stored.key} names <code>{stored.sha}</code>. Current pull request head not verified.
            </p>
          ))}
        </>
      )}
      {approve.isSuccess && <p role="status">Sign-off recorded.</p>}
      {approve.isError && (
        <p role="alert" className="text-destructive">
          {writeErrorMessage(approve.error)}
        </p>
      )}
    </section>
  );
}
