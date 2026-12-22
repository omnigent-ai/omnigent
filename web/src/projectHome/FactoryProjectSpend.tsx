import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { factoryKeys, formatMicroUsd, formatUtcDay, getFactorySpend } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

const SPEND_DAYS = 7;
const REFRESH_MS = 60_000;

/** Mounted only after the project's Factory and beta gates have passed. */
export function FactoryProjectSpend({ projectId }: { projectId: string }) {
  const spend = useQuery({
    queryKey: factoryKeys.spend(projectId, SPEND_DAYS),
    queryFn: () => getFactorySpend(projectId, SPEND_DAYS),
    retry: false,
    staleTime: REFRESH_MS,
    refetchInterval: (query) => (query.state.error ? false : REFRESH_MS),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  if (spend.isPending)
    return (
      <span className="min-w-0 truncate text-xs text-muted-foreground @max-sm/project-header:hidden">
        Loading spend…
      </span>
    );
  if (spend.isError) {
    // A denied refresh must also hide any previously cached cost data.
    if (spend.error instanceof ApiError && [401, 403, 404].includes(spend.error.status))
      return null;
    return (
      <div className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground @max-sm/project-header:hidden">
        <span className="min-w-0 truncate" role="status">
          Spend unavailable
        </span>
        <Button variant="ghost" size="xs" onClick={() => void spend.refetch()}>
          Retry spend
        </Button>
      </div>
    );
  }
  const data = spend.data;
  const unreadable = data.approximation_reasons.includes("unreadable_totals");
  const label = `${data.approximate ? "Approximate spend" : "Spend"}: ${formatMicroUsd(data.total_micros)} · ${SPEND_DAYS} days · Beta`;
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          variant="ghost"
          size="xs"
          aria-label={label}
          title={label}
          className="min-w-0 shrink tabular-nums text-muted-foreground @max-sm/project-header:hidden"
        >
          <span className="min-w-0 truncate @max-3xl/project-header:hidden">{label}</span>
          <span className="hidden min-w-0 truncate @max-3xl/project-header:inline">
            {data.approximate && "≈"}
            {formatMicroUsd(data.total_micros)}
          </span>
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" aria-label="Project spend">
        <h2 className="font-medium">Project spend · last {SPEND_DAYS} days · Beta</h2>
        <table className="w-full text-xs tabular-nums">
          <thead>
            <tr>
              <th scope="col" className="text-left font-medium">
                Day (UTC)
              </th>
              <th scope="col" className="text-right font-medium">
                USD
              </th>
            </tr>
          </thead>
          <tbody>
            {data.by_day.map(({ day, micros }) => (
              <tr key={day}>
                <td>{formatUtcDay(day)}</td>
                <td className="text-right">{formatMicroUsd(micros)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {data.total_micros === 0 && !unreadable && (
          <p className="text-xs">No spend recorded in this window.</p>
        )}
        {data.approximate && (
          <p className="text-xs text-muted-foreground">
            Approximate totals; some usage may not have been collected. Today is still in progress.
          </p>
        )}
        {unreadable && (
          <p className="text-xs text-muted-foreground">
            Some recorded totals could not be read and are excluded.
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}
