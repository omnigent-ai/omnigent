import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { factoryKeys, formatMicroUsd, formatUtcDay, getFactoryTicketSpend } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { readFactorySettings } from "./useFactoryProject";

const DAYS = 30;
const denied = (error: unknown) =>
  error instanceof ApiError && [401, 403, 404].includes(error.status);

/** A read of an existing snapshot only; opening a ticket never starts a calculation. */
export function FactoryTicketSpend({
  projectId,
  ticketId,
}: {
  projectId: string;
  ticketId: string;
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
  if (!available || denied(spend.error)) return null;
  return (
    <>
      <dt className="text-muted-foreground">Ticket cost · Beta</dt>
      <dd className="min-w-0">
        {spend.isPending ? (
          <span className="text-xs text-muted-foreground">Loading cost…</span>
        ) : (
          <Popover>
            <PopoverTrigger asChild>
              <Button variant="ghost" size="xs" className="tabular-nums">
                {spend.isError || spend.data.micros === null
                  ? "Cost unavailable"
                  : `≈ ${formatMicroUsd(spend.data.micros)}${spend.data.partial ? " (partial)" : ""}`}
              </Button>
            </PopoverTrigger>
            <PopoverContent aria-label="Ticket cost details" className="space-y-2 text-xs">
              <h2 className="font-medium">Approximate ticket cost · {DAYS}-day snapshot</h2>
              {spend.isError ? (
                <p role="status">
                  {spend.error instanceof Error ? spend.error.message : "Cost could not be read."}
                </p>
              ) : (
                <>
                  <p>
                    {formatUtcDay(spend.data.first_day)} – {formatUtcDay(spend.data.last_day)} UTC
                  </p>
                  <p>Calculated {new Date(spend.data.as_of * 1000).toISOString()}</p>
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
              <p>
                Ask a project Editor to refresh spend attribution when a new snapshot is needed.
                Retry only reads the last completed result.
              </p>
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
