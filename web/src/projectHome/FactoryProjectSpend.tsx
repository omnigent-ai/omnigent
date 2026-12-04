import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { factoryKeys, getFactorySpend } from "@/lib/factoryApi";
import { formatSessionCostUsd } from "@/lib/formatCost";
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
  if (spend.isPending) return <span className="text-xs text-muted-foreground">Loading spend…</span>;
  if (spend.isError) {
    // A denied refresh must also hide any previously cached cost data.
    if (spend.error instanceof ApiError && [401, 403, 404].includes(spend.error.status))
      return null;
    return (
      <div className="flex items-center gap-1 text-xs text-muted-foreground">
        <span role="status">Spend unavailable</span>
        <Button variant="ghost" size="xs" onClick={() => void spend.refetch()}>
          Retry spend
        </Button>
      </div>
    );
  }
  const data = spend.data;
  const label = `${data.approximate ? "Approximate spend" : "Spend"}: ${formatSessionCostUsd(data.total_micros / 1_000_000)} · 7 days`;
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="xs" className="tabular-nums text-muted-foreground">
          {label}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" aria-label="Project spend">
        <h2 className="font-medium">Project spend · last 7 days</h2>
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
                <td>{new Date(day * 86_400_000).toISOString().slice(0, 10)}</td>
                <td className="text-right">{formatSessionCostUsd(micros / 1_000_000)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {data.total_micros === 0 && <p className="text-xs">No spend recorded in this window.</p>}
        {data.approximate && (
          <p className="text-xs text-muted-foreground">
            Approximate totals; some usage may not have been collected. Today is still in progress.
          </p>
        )}
        {data.approximation_reasons.includes("unreadable_totals") && (
          <p className="text-xs text-muted-foreground">
            Some recorded totals could not be read and are excluded.
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}
