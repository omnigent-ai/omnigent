import { useId, useState } from "react";
import {
  skipToken,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { canEditBoard, formatMicroUsd, formatUtcDay, listIdentities } from "@/lib/factoryApi";
import {
  buildSpendAttribution,
  getSpendAttribution,
  spendKeys,
  type SpendAttributionPage,
  type SpendBuild,
  type SpendDimension,
} from "@/lib/factorySpendApi";
import { ApiError } from "@/lib/sessionsApi";

const readOptions = {
  retry: false,
  staleTime: 60_000,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
} as const;
const isDenied = (error: unknown) =>
  error instanceof ApiError && [401, 403, 404].includes(error.status);
const words = (value: string) => value.replaceAll("_", " ");

function SnapshotRows({
  first,
  projectId,
  days,
  dimension,
  active,
  read,
  restart,
  names,
}: {
  first: SpendAttributionPage;
  projectId: string;
  days: number;
  dimension: SpendDimension;
  active: boolean;
  read: <T>(signal: AbortSignal, action: () => Promise<T>) => Promise<T>;
  restart: () => void;
  names: Map<string, string>;
}) {
  const client = useQueryClient();
  const pageKey = spendKeys.pages(projectId, days, dimension, first.generation);
  const pages = useInfiniteQuery({
    ...readOptions,
    queryKey: pageKey,
    queryFn: ({ pageParam, signal }) =>
      read(signal, () => getSpendAttribution(projectId, days, dimension, pageParam, signal)),
    initialPageParam: null as string | null,
    initialData: { pages: [first], pageParams: [null] as (string | null)[] },
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled: false,
  });
  const loaded = pages.data.pages;
  const changed =
    loaded.some((page) => page.generation !== first.generation) ||
    (pages.error instanceof ApiError && [400, 409].includes(pages.error.status));
  function restartPages() {
    if (!active) return;
    void client.cancelQueries({ queryKey: pageKey, exact: true });
    client.setQueryData(pageKey, { pages: [first], pageParams: [null] });
    restart();
  }
  if (changed)
    return (
      <div role="status" className="space-y-2">
        <p>The snapshot changed or its cursor expired. Restart to read one generation.</p>
        <Button variant="outline" size="sm" disabled={!active} onClick={restartPages}>
          Restart from first page
        </Button>
      </div>
    );
  const items = loaded.flatMap((page) => page.items);
  const pageSkipped = loaded.reduce((sum, page) => sum + page.page_skipped, 0);
  return (
    <>
      <p className="text-sm">
        Loaded {items.length} groups. These rows are separate from the snapshot total above.
      </p>
      {pageSkipped > 0 && (
        <p role="status" className="text-sm">
          {pageSkipped} unreadable groups were skipped across loaded pages.
        </p>
      )}
      <div className="overflow-x-auto">
        <table
          aria-label={dimension === "role" ? "Approximate spend by role" : "Ticket allocation"}
          className="w-full text-left text-sm"
        >
          <thead>
            <tr>
              <th scope="col" className="py-2">
                {dimension === "role" ? "Role" : "Ticket ID"}
              </th>
              <th scope="col">Approximate allocation</th>
              {dimension === "role" && <th scope="col">Contribution metrics</th>}
            </tr>
          </thead>
          <tbody>
            {items.map((item) => {
              const id =
                (dimension === "role" ? item.identity_id : item.ticket_id) ?? "Unavailable";
              return (
                <tr key={id} className="border-t">
                  <th scope="row" className="py-2 font-normal break-all">
                    {names.get(id) ?? id}
                  </th>
                  <td className="tabular-nums">{formatMicroUsd(item.micros)}</td>
                  {dimension === "role" && <td>Unavailable</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {!items.length && (
        <p>No groups in the loaded pages. Check unattributed spend and coverage above.</p>
      )}
      {pages.isError && (
        <p role="status">Could not load more groups. Loaded rows remain available.</p>
      )}
      {pages.hasNextPage && (
        <Button
          variant="outline"
          size="sm"
          disabled={!active || pages.isFetching}
          onClick={() => {
            if (active) void pages.fetchNextPage();
          }}
        >
          Load more
        </Button>
      )}
    </>
  );
}

function SpendTable({
  projectId,
  days,
  dimension,
  active,
  read,
}: {
  projectId: string;
  days: number;
  dimension: SpendDimension;
  active: boolean;
  read: <T>(signal: AbortSignal, action: () => Promise<T>) => Promise<T>;
}) {
  const client = useQueryClient();
  const headKey = spendKeys.head(projectId, days, dimension);
  const head = useQuery({
    ...readOptions,
    queryKey: headKey,
    enabled: active,
    queryFn: ({ signal }) =>
      read(signal, () => getSpendAttribution(projectId, days, dimension, null, signal)),
  });
  const roles = useQuery({
    ...readOptions,
    queryKey: spendKeys.names(projectId),
    enabled: active && dimension === "role" && !!head.data,
    queryFn: ({ signal }) => read(signal, () => listIdentities(projectId, { signal })),
  });
  if (head.isPending) return <p role="status">Loading spend snapshot…</p>;
  if (head.isError)
    return (
      <div role="status" className="space-y-2">
        <p>
          {head.error instanceof ApiError && head.error.status === 409
            ? "Snapshot unavailable. An Editor can build it."
            : "Spend snapshot unavailable."}
        </p>
        <Button
          variant="outline"
          size="sm"
          disabled={!active || head.isFetching}
          onClick={() => {
            if (active) void head.refetch();
          }}
        >
          Retry snapshot
        </Button>
      </div>
    );
  const first = head.data;
  const names = new Map(
    (roles.isError ? [] : (roles.data?.data ?? []))
      .filter((role) => !role.retired)
      .map((role) => [role.id, role.name]),
  );
  const stale = first.last_day < Math.floor(Date.now() / 86_400_000);
  return (
    <div className="space-y-3">
      <p className="text-sm">
        {formatUtcDay(first.first_day)} to {formatUtcDay(first.last_day)} UTC · As of{" "}
        {new Date(first.as_of * 1000).toISOString().slice(0, 19).replace("T", " ") + " UTC"}
      </p>
      <p className="text-xs text-muted-foreground">
        Saved snapshot; later activity is not included.
        {stale && " This snapshot ends before today."}
        {first.building && " A replacement snapshot is building."}
      </p>
      <dl className="grid gap-3 sm:grid-cols-2">
        <div>
          <dt>Snapshot total (all groups)</dt>
          <dd className="text-xl tabular-nums">{formatMicroUsd(first.total_micros)}</dd>
        </div>
        <div>
          <dt>Unattributed {dimension === "role" ? "role" : "ticket"} spend</dt>
          <dd className="text-xl tabular-nums">
            {formatMicroUsd(
              dimension === "role"
                ? first.unattributed_role_micros
                : first.unattributed_ticket_micros,
            )}
          </dd>
        </div>
      </dl>
      <div className="space-y-1 text-xs text-muted-foreground">
        <p>
          Approximate allocations. Unlinked or missing sessions and role labels can leave spend
          unattributed.
        </p>
        <p>{first.limitations}</p>
        {first.partial && (
          <p role="status">Partial snapshot: some source records or groups are excluded.</p>
        )}
        {first.skipped > 0 && (
          <p>
            {first.skipped} source records skipped:{" "}
            {Object.entries(first.skipped_by_source)
              .map(([source, count]) => `${words(source)} (${count})`)
              .join(", ")}
            .
          </p>
        )}
        {first.approximation_reasons.length > 0 && (
          <p>Coverage: {first.approximation_reasons.map(words).join("; ")}.</p>
        )}
        {dimension === "role" && (
          <p>
            Role spend is not per-person spend or a productivity ranking. Historical contributions
            are unavailable. Names come from one page of up to 100 roles; missing or retired names
            use IDs.{roles.isError && " Role names could not be read."}
          </p>
        )}
        {dimension === "ticket" && (
          <p>Ticket allocation groups daily totals; it does not provide per-turn line items.</p>
        )}
      </div>
      <SnapshotRows
        first={first}
        projectId={projectId}
        days={days}
        dimension={dimension}
        active={active}
        read={read}
        names={dimension === "role" ? names : new Map()}
        restart={() => void client.invalidateQueries({ queryKey: headKey, exact: true })}
      />
    </div>
  );
}

/** Explicit snapshot pagination and build steps; opening a table never starts a build. */
export function FactoryProjectSpendBreakdown({
  projectId,
  days,
  permissionLevel,
  active,
}: {
  projectId: string;
  days: number;
  permissionLevel: number;
  active: boolean;
}) {
  const [dimension, setDimension] = useState<SpendDimension>("role");
  const buildDescriptionId = useId();
  const client = useQueryClient();
  const refusal = useQuery({
    queryKey: spendKeys.refusal(projectId),
    queryFn: skipToken,
    initialData: false,
    gcTime: Infinity,
  });
  const status = useQuery({
    queryKey: spendKeys.build(projectId, days),
    queryFn: skipToken,
    initialData: null as SpendBuild | null,
  });
  function refuse() {
    client.setQueryData(spendKeys.refusal(projectId), true);
    void client.cancelQueries({ queryKey: spendKeys.root(projectId) });
  }
  async function read<T>(signal: AbortSignal, action: () => Promise<T>): Promise<T> {
    try {
      return await action();
    } catch (error) {
      if (!signal.aborted && isDenied(error)) refuse();
      throw error;
    }
  }
  const build = useMutation({
    mutationFn: async (windowDays: number) => {
      if (!canEditBoard(permissionLevel) || !active || refusal.data)
        throw new Error("Build unavailable");
      return buildSpendAttribution(projectId, windowDays);
    },
    onSuccess: (data, windowDays) => {
      client.setQueryData(spendKeys.build(projectId, windowDays), data);
      void client.invalidateQueries({ queryKey: spendKeys.heads(projectId, windowDays) });
    },
    onError: (error) => {
      if (error instanceof ApiError && [401, 404].includes(error.status)) refuse();
    },
  });
  if (refusal.data)
    return (
      <p role="status">Spend breakdown is unavailable. Reload the page to check access again.</p>
    );
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Spend dimension">
        <Button
          variant={dimension === "role" ? "secondary" : "ghost"}
          size="sm"
          aria-pressed={dimension === "role"}
          onClick={() => setDimension("role")}
        >
          By role
        </Button>
        <Button
          variant={dimension === "ticket" ? "secondary" : "ghost"}
          size="sm"
          aria-pressed={dimension === "ticket"}
          onClick={() => setDimension("ticket")}
        >
          By ticket
        </Button>
        {canEditBoard(permissionLevel) && (
          <Button
            variant="outline"
            size="sm"
            disabled={!active || build.isPending}
            aria-describedby={buildDescriptionId}
            onClick={() => build.mutate(days)}
          >
            {status.data?.building ? "Continue building" : "Build spend breakdown"}
          </Button>
        )}
      </div>
      {canEditBoard(permissionLevel) && (
        <p id={buildDescriptionId} className="text-sm text-muted-foreground">
          Works out the selected window's spend by role and by ticket. Each click runs one step, so
          keep clicking Continue building until it finishes. Larger projects take more steps.
        </p>
      )}
      {status.data?.building && (
        <p role="status">
          The last build step is incomplete. Continue manually to advance one bounded step
          {status.data.progress ? ` (${words(status.data.progress.phase)})` : ""}.
        </p>
      )}
      {build.isError && build.variables === days && (
        <p role="status">
          {build.error instanceof ApiError && build.error.status === 403
            ? "Build is not allowed. You can still read saved spend snapshots."
            : "The build could not finish. Try the manual action again."}
        </p>
      )}
      {(["role", "ticket"] as const).map((value) => (
        <section
          key={value}
          aria-label={value === "role" ? "Role allocation" : "Ticket allocation"}
          hidden={dimension !== value}
        >
          <SpendTable
            projectId={projectId}
            days={days}
            dimension={value}
            active={active && dimension === value}
            read={read}
          />
        </section>
      ))}
    </div>
  );
}
