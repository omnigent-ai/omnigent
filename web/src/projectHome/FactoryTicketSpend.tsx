import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { factoryKeys, formatMicroUsd, formatUtcDay, getFactoryTicketSpend } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { readFactorySettings } from "./useFactoryProject";
import { useSpendBuild } from "./useSpendBuild";

const DAYS = 30;
const denied = (error: unknown) =>
  error instanceof ApiError && [401, 403, 404].includes(error.status);
// The server's no-snapshot 409 text; any other 409, such as a snapshot replaced mid-read,
// shows its own error and Retry, never the Calculate offer.
const NOT_CALCULATED = "This hasn't been calculated yet";
const notBuilt = (error: unknown) =>
  error instanceof ApiError && error.status === 409 && error.message.startsWith(NOT_CALCULATED);

/** Reads the saved snapshot; only an Editor's explicit Calculate click runs a build step. */
export function FactoryTicketSpend({
  projectId,
  ticketId,
  permissionLevel,
}: {
  projectId: string;
  ticketId: string;
  permissionLevel: number;
}) {
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    retry: false,
  });
  const available =
    !settings.isError && settings.data?.enabled === true && settings.data.beta_available === true;
  const spend = useQuery({
    queryKey: factoryKeys.ticketSpend(projectId, ticketId, DAYS),
    queryFn: () => getFactoryTicketSpend(projectId, ticketId, DAYS),
    enabled: (query) => available && !denied(query.state.error),
    retry: false,
    staleTime: Infinity,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const { canBuild, refused, status, build } = useSpendBuild(
    projectId,
    DAYS,
    permissionLevel,
    available,
  );
  if (!available || denied(spend.error)) return null;
  if (refused)
    return (
      <>
        <dt className="text-muted-foreground">Ticket cost · 30-day estimate · Beta</dt>
        <dd className="min-w-0 text-xs text-muted-foreground" role="status">
          Ticket cost is unavailable. Reload the page to check access again.
        </dd>
      </>
    );
  const missing = spend.isError && notBuilt(spend.error);
  let label = "Cost unavailable";
  if (missing) label = "Not calculated yet";
  else if (!spend.isError && spend.data && spend.data.micros !== null)
    label =
      (spend.data.micros === 0 ? "No cost recorded" : `≈ ${formatMicroUsd(spend.data.micros)}`) +
      (spend.data.partial ? " (partial)" : "");
  return (
    <>
      <dt className="text-muted-foreground">Ticket cost · 30-day estimate · Beta</dt>
      <dd className="min-w-0">
        {spend.isPending ? (
          <span className="text-xs text-muted-foreground">Loading cost…</span>
        ) : (
          <Popover>
            <PopoverTrigger asChild>
              <Button variant="ghost" size="xs" className="tabular-nums">
                {label}
              </Button>
            </PopoverTrigger>
            <PopoverContent aria-label="Ticket cost details" className="space-y-2 text-xs">
              <h2 className="font-medium">Approximate ticket cost · {DAYS}-day snapshot</h2>
              {spend.isError ? (
                <p role="status">
                  {missing
                    ? "No cost snapshot has been calculated for the last 30 days yet."
                    : spend.error instanceof Error
                      ? spend.error.message
                      : "Cost could not be read."}
                </p>
              ) : (
                <>
                  <p>
                    {formatUtcDay(spend.data.first_day)} – {formatUtcDay(spend.data.last_day)} UTC
                  </p>
                  <p>Calculated {new Date(spend.data.as_of * 1000).toISOString()}</p>
                  {spend.data.micros === 0 && (
                    <p>This snapshot attributes no spend to this ticket.</p>
                  )}
                  {spend.data.micros === null && (
                    <p>Damaged records make this ticket's share unknown in this snapshot.</p>
                  )}
                  <p>
                    Root session-day costs allocated by ticket activity, then overlapping links.
                    This is an estimate.
                  </p>
                  {spend.data.partial && (
                    <p>
                      Partial snapshot: {spend.data.skipped + spend.data.page_skipped} skipped
                      records. Missing allocation is unknown.
                    </p>
                  )}
                  <p>{spend.data.limitations}</p>
                  {spend.data.approximation_reasons.length > 0 && (
                    <p>{spend.data.approximation_reasons.join(", ")}</p>
                  )}
                </>
              )}
              {canBuild && (missing || !spend.isError) ? (
                <>
                  {status?.building && (
                    <p role="status">
                      The calculation is part done. Continue to run its next bounded step.
                    </p>
                  )}
                  {build.isError && (
                    <p role="status">
                      {build.error instanceof ApiError && build.error.status === 403
                        ? "Calculating is not allowed. You can still read saved costs."
                        : build.error instanceof ApiError && build.error.status === 409
                          ? build.error.message
                          : "The calculation could not finish. Try again."}
                    </p>
                  )}
                  <Button
                    variant="outline"
                    size="xs"
                    disabled={build.isPending}
                    onClick={() => build.mutate(DAYS)}
                  >
                    {status?.building ? "Continue calculating" : "Calculate"}
                  </Button>
                </>
              ) : (
                missing && (
                  <p>
                    A project Editor can calculate it from this ticket or the project's spend
                    breakdown.
                  </p>
                )
              )}
              <Button
                variant="outline"
                size="xs"
                disabled={spend.isFetching}
                onClick={() => void spend.refetch()}
              >
                Retry cost read
              </Button>
            </PopoverContent>
          </Popover>
        )}
      </dd>
    </>
  );
}
