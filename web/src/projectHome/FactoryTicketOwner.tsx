import { useState } from "react";
import {
  skipToken,
  useInfiniteQuery,
  useQuery,
  useQueryClient,
  type UseMutationResult,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  factoryKeys,
  listTicketOwnerCandidates,
  writeErrorMessage,
  type Ticket,
  type TicketOwnerChange,
} from "@/lib/factoryApi";
import { FactoryAvatar } from "./FactoryAvatar";

export function FactoryTicketOwner({
  projectId,
  ticket,
  canManage,
  write,
}: {
  projectId: string;
  ticket: Ticket;
  canManage: boolean;
  write: UseMutationResult<unknown, Error, TicketOwnerChange>;
}) {
  const [open, setOpen] = useState(false);
  const [expected, setExpected] = useState<string | null>(null);
  const [reloading, setReloading] = useState(false);
  const [reloadError, setReloadError] = useState<Error | null>(null);
  const client = useQueryClient();
  const reloadRequired = useQuery<Error | null>({
    queryKey: factoryKeys.ticketOwnerReload(projectId, ticket.id),
    queryFn: skipToken,
    initialData: null,
    enabled: false,
    gcTime: Number.POSITIVE_INFINITY,
  });
  const people = useInfiniteQuery({
    queryKey: ["factory", projectId, "ticket-owner-candidates"],
    queryFn: ({ pageParam }) => listTicketOwnerCandidates(projectId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: open && canManage,
    retry: false,
  });
  const supported = ticket.owner_id !== undefined;
  const stale = open && expected !== ticket.owner_id;
  const conflict = reloadRequired.data !== null;
  const owner = ticket.owner_id;
  return (
    <>
      <dt className="text-muted-foreground">Owner</dt>
      <dd className="min-w-0 break-words">
        {!canManage || !supported ? (
          <span>{supported ? owner || "Unassigned" : "Unavailable on this server"}</span>
        ) : (
          <Popover
            open={open}
            onOpenChange={(next) => {
              if (write.isPending) return;
              if (next && !conflict) {
                setExpected(owner ?? null);
                write.reset();
                setReloadError(null);
              }
              setOpen(next);
            }}
          >
            <PopoverTrigger asChild>
              <Button variant="ghost" size="sm" aria-label="Ticket owner" className="max-w-full">
                <FactoryAvatar name={owner || "Unassigned"} className="size-5" />
                <span className="truncate">{owner || "Unassigned"}</span>
              </Button>
            </PopoverTrigger>
            <PopoverContent aria-label="Choose ticket owner" className="space-y-2">
              <h2 className="text-sm font-medium">Assign responsibility</h2>
              <p className="text-xs text-muted-foreground">
                Existing project members only. Requester and access stay unchanged.
              </p>
              {people.isPending ? (
                <p role="status">Loading people…</p>
              ) : people.isError ? (
                <>
                  <p role="alert">{writeErrorMessage(people.error)}</p>
                  <Button size="sm" onClick={() => void people.refetch()}>
                    Retry people
                  </Button>
                </>
              ) : (
                <div className="max-h-64 overflow-y-auto" role="group" aria-label="Project people">
                  {[
                    ...new Set(
                      people.data.pages.flatMap((page) =>
                        page.data.map((person) => person.user_id),
                      ),
                    ),
                  ].map((user) => (
                    <Button
                      key={user}
                      variant={user === owner ? "secondary" : "ghost"}
                      size="sm"
                      className="w-full justify-start"
                      disabled={write.isPending || stale || conflict || user === owner}
                      onClick={() =>
                        write.mutate(
                          { owner_id: user, expected_owner_id: expected },
                          { onSuccess: () => setOpen(false) },
                        )
                      }
                    >
                      <FactoryAvatar name={user} className="size-5" />
                      <span className="truncate">{user}</span>
                    </Button>
                  ))}
                  {people.data.pages.every((page) => !page.data.length) && (
                    <p className="text-xs">No eligible people in this project.</p>
                  )}
                  {people.hasNextPage && (
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={people.isFetchingNextPage}
                      onClick={() => void people.fetchNextPage()}
                    >
                      More people
                    </Button>
                  )}
                </div>
              )}
              {write.error && (
                <p role="alert" className="text-xs text-destructive">
                  {writeErrorMessage(write.error)}
                </p>
              )}
              {(stale || conflict) && (
                <>
                  <p className="text-xs">The owner changed. Reload before choosing again.</p>
                  {reloadError && (
                    <p role="alert" className="text-xs text-destructive">
                      {writeErrorMessage(reloadError)}
                    </p>
                  )}
                  <Button
                    size="sm"
                    disabled={reloading}
                    onClick={() => {
                      setReloading(true);
                      setReloadError(null);
                      void client
                        .refetchQueries(
                          { queryKey: factoryKeys.ticket(projectId, ticket.id), exact: true },
                          { throwOnError: true },
                        )
                        .then(() => {
                          const state = client.getQueryState(
                            factoryKeys.ticket(projectId, ticket.id),
                          );
                          if (state?.status !== "success" || state.fetchStatus !== "idle") {
                            throw new Error("The ticket could not be reloaded. Try again.");
                          }
                          write.reset();
                          setReloadError(null);
                          setOpen(false);
                        })
                        .catch((error: Error) => setReloadError(error))
                        .finally(() => setReloading(false));
                    }}
                  >
                    Reload ticket
                  </Button>
                </>
              )}
            </PopoverContent>
          </Popover>
        )}
      </dd>
    </>
  );
}
