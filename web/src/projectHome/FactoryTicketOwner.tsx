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
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import {
  factoryKeys,
  listTicketOwnerCandidates,
  writeErrorMessage,
  type Ticket,
  type TicketOwnerChange,
} from "@/lib/factoryApi";
import { FactoryAvatar } from "./FactoryAvatar";
import { personName } from "./factoryTicketLabels";

function ownerDisplay(user: string, viewerId: string | null): string {
  const name = personName(user);
  return user === viewerId ? `${name} (you)` : name;
}

export function FactoryTicketOwner({
  projectId,
  ticket,
  viewerId,
  canManage,
  write,
}: {
  projectId: string;
  ticket: Ticket;
  viewerId: string | null;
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
  const ownerName = owner ? personName(owner) : "Unassigned";
  const ownerLabel = owner ? ownerDisplay(owner, viewerId) : ownerName;
  return (
    <>
      <dt className="text-muted-foreground">Owner</dt>
      <dd className="min-w-0 break-words">
        {!canManage || !supported ? (
          supported ? (
            <span className="inline-flex min-w-0 items-center gap-1" title={owner || undefined}>
              {owner && <FactoryAvatar name={ownerName} colorKey={owner} />}
              <span className="truncate">{ownerLabel}</span>
            </span>
          ) : (
            <span>Unavailable on this server</span>
          )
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
              <Button
                variant="ghost"
                size="sm"
                aria-label="Ticket owner"
                title={owner || undefined}
                className="max-w-full"
              >
                <FactoryAvatar name={ownerName} colorKey={owner || undefined} />
                <span className="truncate">{ownerLabel}</span>
              </Button>
            </PopoverTrigger>
            <PopoverContent
              aria-label="Choose ticket owner"
              className="space-y-2"
              onOpenAutoFocus={(event) => {
                // Start on the first actionable control, not a disabled row's focusable wrapper.
                const first = (
                  event.currentTarget as HTMLElement | null
                )?.querySelector<HTMLElement>("button:not(:disabled)");
                if (!first) return;
                event.preventDefault();
                first.focus();
              }}
            >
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
                  <TooltipProvider delayDuration={300}>
                    {[
                      ...new Set(
                        people.data.pages.flatMap((page) =>
                          page.data.map((person) => person.user_id),
                        ),
                      ),
                    ].map((user) => {
                      const rowName = `${ownerDisplay(user, viewerId)} ${user}`;
                      const rowDisabled = write.isPending || stale || conflict || user === owner;
                      return (
                        <Tooltip key={user}>
                          {/* A disabled row's wrapper takes focus and hover, so its email stays reachable. */}
                          <TooltipTrigger asChild>
                            <span
                              className={
                                rowDisabled
                                  ? "block rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-ring [&_[disabled]]:pointer-events-none"
                                  : "block"
                              }
                              role={rowDisabled ? "group" : undefined}
                              tabIndex={rowDisabled ? 0 : undefined}
                              aria-label={rowDisabled ? rowName : undefined}
                              aria-disabled={rowDisabled || undefined}
                            >
                              <Button
                                variant={user === owner ? "secondary" : "ghost"}
                                size="sm"
                                className="w-full justify-start"
                                aria-label={rowName}
                                disabled={rowDisabled}
                                onClick={() =>
                                  write.mutate(
                                    { owner_id: user, expected_owner_id: expected },
                                    { onSuccess: () => setOpen(false) },
                                  )
                                }
                              >
                                <FactoryAvatar name={personName(user)} colorKey={user} />
                                <span className="min-w-0 truncate">
                                  {ownerDisplay(user, viewerId)}
                                </span>
                              </Button>
                            </span>
                          </TooltipTrigger>
                          {/* Above the row, kept on screen, so long emails stay readable on a phone. */}
                          <TooltipContent
                            side="top"
                            align="start"
                            collisionPadding={8}
                            className="break-all"
                          >
                            {user}
                          </TooltipContent>
                        </Tooltip>
                      );
                    })}
                  </TooltipProvider>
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
