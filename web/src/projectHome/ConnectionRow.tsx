import { cloneElement, useEffect, useRef, type ReactElement, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { watcherStateLabel, watcherActionLabel, type WatcherAction } from "@/lib/factoryApi";

export const CONNECTIONS_READ_ONLY = "Connection settings are read-only for your project role.";

export function connectionCount(count: number, more = false) {
  const label = `${count}${more ? "+" : ""}`;
  return { label, summary: `${label} configured` };
}

export function connectionStateLabel(state: string) {
  const label = watcherStateLabel(state);
  return label === "Unavailable" ? "Unknown" : label;
}

export function ConnectionRow({
  label,
  state,
  health,
  action,
  actions,
  children,
  selected,
}: {
  selected?: boolean;
  label: string;
  state: string;
  health?: string;
  action?: WatcherAction | null;
  actions?: ReactNode;
  children: ReactNode;
}) {
  const actionNote = watcherActionLabel(action);
  const stateLabel = connectionStateLabel(state);
  const healthLabel = health ? connectionStateLabel(health) : stateLabel;
  return (
    <li
      data-selected={selected || undefined}
      aria-current={selected || undefined}
      className="space-y-1 rounded-md px-2 py-1.5 text-sm data-[selected=true]:ring-2 data-[selected=true]:ring-primary"
    >
      <p className="font-medium break-words">{label}</p>
      <p className="text-muted-foreground">
        {health && health !== "healthy" && stateLabel !== healthLabel
          ? `${stateLabel} · ${healthLabel}`
          : stateLabel}
      </p>
      {actionNote && <p className="text-xs text-muted-foreground">{actionNote}</p>}
      <details>
        <summary className="cursor-pointer text-muted-foreground">Connection details</summary>
        <div className="space-y-1 pt-1">{children}</div>
      </details>
      {actions && <div className="flex flex-wrap items-center gap-2 pt-2">{actions}</div>}
    </li>
  );
}

export function ConnectionListState({
  pending,
  error,
  empty,
  incomplete,
  retry,
  fetching,
  missingSelection,
}: {
  missingSelection?: boolean;
  pending?: boolean;
  error?: boolean;
  empty?: boolean;
  incomplete?: boolean;
  retry?: () => void;
  fetching?: boolean;
}) {
  return (
    <>
      {pending && <p role="status">Loading connections…</p>}
      {error && (
        <div role="alert" className="space-y-2 text-sm">
          <p>Couldn't load connection details. Please retry.</p>
          <Button size="sm" variant="outline" disabled={fetching} onClick={retry}>
            Retry
          </Button>
        </div>
      )}
      {!pending && !error && empty && <p>No connections configured.</p>}
      {missingSelection && <p>This connection isn’t in the loaded list.</p>}
      {incomplete && <p className="text-xs text-muted-foreground">More connections may exist.</p>}
    </>
  );
}

interface ConnectionQuery {
  isPending: boolean;
  isError: boolean;
  isSuccess: boolean;
  isFetching: boolean;
  isFetchNextPageError: boolean;
  hasNextPage: boolean;
  refetch: () => unknown;
  fetchNextPage: () => unknown;
}

export function ConnectionList({
  query,
  rows,
  label,
  errorHelp,
  selectedId,
}: {
  selectedId?: string;
  query: ConnectionQuery;
  rows: ReactElement<{ selected?: boolean }>[];
  label?: string;
  errorHelp?: ReactNode;
}) {
  const list = useRef<HTMLUListElement>(null);
  const found = !!selectedId && rows.some((row) => row.key === selectedId);
  useEffect(() => {
    if (found)
      list.current?.querySelector("[data-selected=true]")?.scrollIntoView?.({ block: "nearest" });
  }, [found, selectedId]);
  return (
    <>
      <ul ref={list} className="space-y-2" aria-label={label}>
        {rows.map((row) => cloneElement(row, { selected: !!selectedId && row.key === selectedId }))}
      </ul>
      <ConnectionListState
        pending={query.isPending}
        error={query.isError}
        empty={query.isSuccess && rows.length === 0}
        missingSelection={!!selectedId && query.isSuccess && !found}
        incomplete={query.hasNextPage}
        fetching={query.isFetching}
        retry={() => void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())}
      />
      {query.isError && errorHelp}
      {query.hasNextPage && !query.isError && (
        <Button
          size="sm"
          variant="outline"
          disabled={query.isFetching}
          onClick={() => void query.fetchNextPage()}
        >
          Show more
        </Button>
      )}
    </>
  );
}
