import { useCallback, useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  ExternalLinkIcon,
  FolderIcon,
  Loader2Icon,
  MessageSquareIcon,
  PlayIcon,
  RefreshCwIcon,
  SearchIcon,
  TerminalIcon,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useAgents } from "@/hooks/useAgents";
import { useHosts, type Host } from "@/hooks/useHosts";
import {
  fetchPrimeSessions,
  openPrimeSessionInOmnigent,
  type PrimeSessionCounts,
  type PrimeSessionFilterStatus,
  type PrimeSessionSummary,
} from "@/hooks/usePrimeSessions";
import { useNavigate } from "@/lib/routing";
import { cn } from "@/lib/utils";

const PAGE_SIZE = 50;

function isPrimeReady(host: Host): boolean {
  const value = host.configured_harnesses?.["prime-native"];
  return value === true || value === "ready";
}

function shortenPath(path: string | null): string {
  if (!path) return "";
  return path.replace(/^\/(?:Users|home)\/[^/]+/, "~");
}

function formatRelativeTime(iso: string | null): string {
  if (!iso) return "";
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDays = Math.floor(diffHr / 24);
  if (diffDays < 30) return `${diffDays}d ago`;
  return new Date(ms).toLocaleDateString();
}

function StatusDot({ status }: { status: PrimeSessionSummary["status"] }) {
  if (status === "running") {
    return (
      <span className="relative flex h-2.5 w-2.5 shrink-0" title="Running">
        <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-400 opacity-75" />
        <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-emerald-500" />
      </span>
    );
  }
  if (status === "idle") {
    return (
      <span
        className="inline-flex h-2.5 w-2.5 shrink-0 rounded-full bg-amber-400"
        title="Idle (live daemon worker)"
      />
    );
  }
  return (
    <span
      className="inline-flex h-2.5 w-2.5 shrink-0 rounded-full bg-muted-foreground/40"
      title="Inactive (saved session)"
    />
  );
}

export function PrimeSessionsPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data: hosts = [], isLoading: hostsLoading } = useHosts();
  const { data: agents = [] } = useAgents();

  const onlineHosts = useMemo(
    () => hosts.filter((host) => host.status === "online"),
    [hosts],
  );
  const defaultHostId = useMemo(() => {
    const primeHost = onlineHosts.find(isPrimeReady);
    return (primeHost ?? onlineHosts[0])?.host_id ?? null;
  }, [onlineHosts]);

  const [selectedHostId, setSelectedHostId] = useState<string | null>(null);
  const activeHostId = useMemo(() => {
    if (selectedHostId && onlineHosts.some((h) => h.host_id === selectedHostId)) {
      return selectedHostId;
    }
    return defaultHostId;
  }, [selectedHostId, onlineHosts, defaultHostId]);

  const primeAgent = useMemo(
    () =>
      agents.find(
        (agent) => agent.name === "prime-native-ui" || agent.harness === "prime-native",
      ) ?? null,
    [agents],
  );

  const [statusFilter, setStatusFilter] = useState<PrimeSessionFilterStatus>("all");
  const [searchInput, setSearchInput] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [sessions, setSessions] = useState<PrimeSessionSummary[]>([]);
  const [counts, setCounts] = useState<PrimeSessionCounts>({
    running: 0,
    idle: 0,
    inactive: 0,
    total: 0,
  });
  const [totalFiltered, setTotalFiltered] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [openingId, setOpeningId] = useState<string | null>(null);
  const [openError, setOpenError] = useState<string | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(searchInput), 200);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  const loadPage = useCallback(
    async ({
      hostId,
      status,
      q,
      offset,
      append,
      refresh,
      signal,
    }: {
      hostId: string;
      status: PrimeSessionFilterStatus;
      q: string;
      offset: number;
      append: boolean;
      refresh: boolean;
      signal?: AbortSignal;
    }) => {
      if (append) {
        setLoadingMore(true);
      } else {
        setLoading(true);
        setError(null);
      }
      try {
        const res = await fetchPrimeSessions(hostId, {
          status,
          q,
          limit: PAGE_SIZE,
          offset,
          refresh,
          signal,
        });
        if (signal?.aborted) return;
        setCounts(res.counts);
        setTotalFiltered(res.total_filtered);
        setHasMore(res.has_more);
        setSessions((prev) => (append ? [...prev, ...res.sessions] : res.sessions));
      } catch (err) {
        if (signal?.aborted) return;
        setError(err instanceof Error ? err.message : "Failed to load Prime Agent sessions");
      } finally {
        if (!signal?.aborted) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (!activeHostId) {
      setSessions([]);
      setCounts({ running: 0, idle: 0, inactive: 0, total: 0 });
      setTotalFiltered(0);
      setHasMore(false);
      return;
    }
    const controller = new AbortController();
    void loadPage({
      hostId: activeHostId,
      status: statusFilter,
      q: debouncedQuery,
      offset: 0,
      append: false,
      refresh: false,
      signal: controller.signal,
    });
    return () => controller.abort();
  }, [activeHostId, statusFilter, debouncedQuery, loadPage]);

  const handleRefresh = useCallback(() => {
    if (!activeHostId) return;
    void loadPage({
      hostId: activeHostId,
      status: statusFilter,
      q: debouncedQuery,
      offset: 0,
      append: false,
      refresh: true,
    });
  }, [activeHostId, statusFilter, debouncedQuery, loadPage]);

  const handleLoadMore = useCallback(() => {
    if (!activeHostId || loadingMore || !hasMore) return;
    void loadPage({
      hostId: activeHostId,
      status: statusFilter,
      q: debouncedQuery,
      offset: sessions.length,
      append: true,
      refresh: false,
    });
  }, [activeHostId, loadingMore, hasMore, statusFilter, debouncedQuery, sessions.length, loadPage]);

  const handleOpen = useCallback(
    async (session: PrimeSessionSummary) => {
      if (!activeHostId) return;
      if (session.omnigent_session_id) {
        navigate(`/c/${encodeURIComponent(session.omnigent_session_id)}`);
        return;
      }
      if (!primeAgent) {
        setOpenError(
          "No prime-native-ui agent is registered on this server. Ensure prime-agent is installed on the host.",
        );
        return;
      }
      setOpeningId(session.session_id);
      setOpenError(null);
      try {
        const { sessionId } = await openPrimeSessionInOmnigent(session, {
          hostId: activeHostId,
          primeAgentId: primeAgent.id,
        });
        void queryClient.invalidateQueries({ queryKey: ["conversations"] });
        navigate(`/c/${encodeURIComponent(sessionId)}`);
      } catch (err) {
        setOpenError(err instanceof Error ? err.message : "Failed to open Prime Agent session");
      } finally {
        setOpeningId(null);
      }
    },
    [activeHostId, navigate, primeAgent, queryClient],
  );

  const filterTabs: { id: PrimeSessionFilterStatus; label: string; count: number }[] = [
    { id: "all", label: "All", count: counts.total },
    { id: "running", label: "Running", count: counts.running },
    { id: "idle", label: "Idle", count: counts.idle },
    { id: "inactive", label: "Inactive", count: counts.inactive },
  ];

  return (
    <div className="flex h-full min-h-0 flex-1 flex-col bg-background">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-6 py-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <TerminalIcon className="h-5 w-5 text-muted-foreground" />
            <h1 className="text-lg font-semibold tracking-tight">Prime Agents</h1>
          </div>
          <p className="mt-0.5 text-xs text-muted-foreground tabular-nums">
            {counts.running} running, {counts.idle} idle, {counts.inactive} inactive
          </p>
        </div>

        <div className="flex items-center gap-2">
          {onlineHosts.length > 1 && (
            <select
              aria-label="Select host"
              className="h-8 rounded-md border border-input bg-background px-2.5 text-xs text-foreground"
              value={activeHostId ?? ""}
              onChange={(e) => setSelectedHostId(e.target.value)}
            >
              {onlineHosts.map((host) => (
                <option key={host.host_id} value={host.host_id}>
                  {host.name || host.host_id}
                </option>
              ))}
            </select>
          )}
          <Button
            variant="outline"
            size="sm"
            onClick={handleRefresh}
            disabled={!activeHostId || loading}
          >
            <RefreshCwIcon className={cn("mr-1.5 h-3.5 w-3.5", loading && "animate-spin")} />
            Refresh
          </Button>
        </div>
      </header>

      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-6 py-3">
        <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="Session state">
          {filterTabs.map((tab) => {
            const active = statusFilter === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setStatusFilter(tab.id)}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-medium transition-colors",
                  active
                    ? "bg-primary text-primary-foreground"
                    : "bg-muted/60 text-muted-foreground hover:bg-muted hover:text-foreground",
                )}
              >
                <span>{tab.label}</span>
                <span className="tabular-nums opacity-80">{tab.count}</span>
              </button>
            );
          })}
        </div>

        <div className="relative w-full sm:w-72">
          <SearchIcon className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="Search by message, directory, model, id..."
            className="h-8 pl-8 text-xs"
            aria-label="Search Prime Agent sessions"
          />
        </div>
      </div>

      {openError && (
        <div className="border-b border-destructive/30 bg-destructive/10 px-6 py-2 text-xs text-destructive">
          {openError}
        </div>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto px-6 py-4">
        {hostsLoading ? (
          <div className="flex items-center justify-center py-12 text-sm text-muted-foreground">
            <Loader2Icon className="mr-2 h-4 w-4 animate-spin" />
            Loading connected hosts...
          </div>
        ) : !activeHostId ? (
          <div className="rounded-lg border border-dashed border-border p-8 text-center text-sm text-muted-foreground">
            No online hosts connected. Start <code>omni host</code> on a machine running{" "}
            <code>prime-agent</code> to browse its sessions.
          </div>
        ) : error ? (
          <div className="rounded-lg border border-destructive/30 bg-destructive/10 p-4 text-sm text-destructive">
            {error}
          </div>
        ) : loading && sessions.length === 0 ? (
          <div className="flex items-center justify-center py-12 text-sm text-muted-foreground">
            <Loader2Icon className="mr-2 h-4 w-4 animate-spin" />
            Discovering Prime Agent sessions...
          </div>
        ) : sessions.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border p-8 text-center text-sm text-muted-foreground">
            No Prime Agent sessions match this filter.
          </div>
        ) : (
          <div className="space-y-1.5">
            {sessions.map((session) => {
              const title =
                session.name ||
                session.first_message ||
                `Session ${session.session_id.slice(0, 8)}`;
              const isOpening = openingId === session.session_id;
              const actionLabel = session.omnigent_session_id
                ? "Open in Omni"
                : session.is_live
                  ? "Attach"
                  : "Resume";
              return (
                <div
                  key={session.session_id}
                  className="group flex items-center justify-between gap-4 rounded-lg border border-border/70 bg-card/40 px-3.5 py-2.5 transition-colors hover:border-border hover:bg-accent/40"
                >
                  <div className="flex min-w-0 flex-1 items-start gap-3">
                    <div className="mt-1.5">
                      <StatusDot status={session.status} />
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-sm font-medium text-foreground">
                          {title}
                        </span>
                        {session.model && (
                          <span className="hidden shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground sm:inline-block">
                            {session.model}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-muted-foreground">
                        {session.cwd && (
                          <span className="inline-flex max-w-xs items-center gap-1 truncate">
                            <FolderIcon className="h-3 w-3 shrink-0" />
                            <span className="truncate">{shortenPath(session.cwd)}</span>
                          </span>
                        )}
                        <span className="inline-flex items-center gap-1 tabular-nums">
                          <MessageSquareIcon className="h-3 w-3 shrink-0" />
                          {session.message_count}
                        </span>
                        {session.modified_at && (
                          <span className="tabular-nums">
                            {formatRelativeTime(session.modified_at)}
                          </span>
                        )}
                        <span className="font-mono text-[10px] opacity-60">
                          {session.active_session_id || session.session_id.slice(0, 8)}
                        </span>
                      </div>
                    </div>
                  </div>

                  <Button
                    size="sm"
                    variant={session.omnigent_session_id ? "secondary" : "outline"}
                    disabled={Boolean(openingId)}
                    onClick={() => void handleOpen(session)}
                    className="shrink-0"
                  >
                    {isOpening ? (
                      <Loader2Icon className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                    ) : session.omnigent_session_id ? (
                      <ExternalLinkIcon className="mr-1.5 h-3.5 w-3.5" />
                    ) : (
                      <PlayIcon className="mr-1.5 h-3.5 w-3.5" />
                    )}
                    {actionLabel}
                  </Button>
                </div>
              );
            })}

            {hasMore && (
              <div className="flex items-center justify-center pt-3">
                <Button variant="outline" size="sm" onClick={handleLoadMore} disabled={loadingMore}>
                  {loadingMore && <Loader2Icon className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
                  Load more ({sessions.length} of {totalFiltered})
                </Button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export default PrimeSessionsPage;
