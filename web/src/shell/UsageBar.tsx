import { useEffect, useState, useSyncExternalStore } from "react";
import { useQueries } from "@tanstack/react-query";
import { AlertTriangleIcon, ChevronDownIcon } from "lucide-react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { Badge } from "@/components/ui/badge";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { type Host, useHosts } from "@/hooks/useHosts";
import { useNowSelector } from "@/hooks/useNow";
import { sessionQueryOptions } from "@/hooks/useSession";
import { useLoadedConversation } from "@/hooks/useSidebarData";
import {
  capitalizeAgentName,
  useHarnessLabels,
  useIdleUsageProviders,
  useUsageHarnesses,
} from "@/lib/agentLabels";
import { agentRootName } from "@/lib/forkHarness";
import { formatSessionCostUsd } from "@/lib/formatCost";
import { getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch, getIdentityStatus, subscribeIdentity } from "@/lib/identity";
import { parseRateLimits } from "@/lib/sse";
import {
  nativeCodingAgentForHarness,
  nativeCodingAgentForSubagentWrapper,
  WRAPPER_LABEL_KEY,
} from "@/lib/nativeCodingAgents";
import { formatDuration, formatMessageTimestamp } from "@/lib/relativeTime";
import { isTempConvId } from "@/lib/tempConversationId";
import type { RateLimitWindow, Session } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

function subscribe(notify: () => void) {
  const unsubscribe = conversationRegistry.subscribe(notify);
  const unsubscribeDisposed = conversationRegistry.subscribeDisposed(notify);
  return () => {
    unsubscribe();
    unsubscribeDisposed();
  };
}

interface UsageEntry {
  id: string | null;
  harness: string;
  agent: string | null;
}

// A stable primitive keeps streamed text from re-rendering the bar.
function liveSessions() {
  return JSON.stringify(
    conversationRegistry.all().flatMap((entry) => {
      const { sessionHarness, boundAgentName, subAgentName, conversationLoadError } =
        entry.getState();
      if (entry.disposed || isTempConvId(entry.id) || !sessionHarness || conversationLoadError)
        return [];
      const harness = nativeCodingAgentForHarness(sessionHarness)?.harness ?? sessionHarness;
      return [{ id: entry.id, harness, agent: subAgentName ?? boundAgentName }];
    }),
  );
}

function quotaWindow(
  { model, windowMinutes, usedPercent, resetsAt }: RateLimitWindow,
  slot: number,
) {
  const duration = !windowMinutes
    ? (["Primary", "Secondary"][slot] ?? `Window ${slot + 1}`)
    : windowMinutes % 1440 === 0
      ? `${windowMinutes / 1440}d`
      : formatDuration(windowMinutes * 60);
  const used = usedPercent === undefined ? null : Math.round(usedPercent);
  return {
    slot,
    windowLabel: model ? `${model} ${duration}` : duration,
    resetsAt,
    used,
    nearLimit: usedPercent !== undefined && usedPercent >= 90,
  };
}

type IdleReading = "loading" | "unavailable" | { observedAt: number; windows: RateLimitWindow[] };

interface UsageRow {
  session: UsageEntry;
  label: string;
  multiple: boolean;
  supported: boolean;
  provider?: string;
}

function SessionUsage({
  session: { id, harness, agent },
  label,
  multiple,
  supported,
  expanded,
  idle,
}: UsageRow & {
  idle?: IdleReading;
  expanded: boolean;
}) {
  const cost = useConversationEntryValue(id, (state) => (supported ? state.sessionCostUsd : null));
  const liveLimits = useConversationEntryValue(id, (state) =>
    supported ? state.sessionRateLimits : null,
  );
  const title = useLoadedConversation(id)?.title || (multiple ? id : null);
  const snapshot = !id && typeof idle === "object" ? idle : null;
  const now = useNowSelector((date) => date.getTime(), { enabled: !!liveLimits || !!snapshot });
  const fresh = snapshot && now < (snapshot.observedAt + 300) * 1000;
  const limits = id ? liveLimits : fresh ? snapshot.windows : null;
  const active = (limits ?? [])
    .map(quotaWindow)
    .filter(({ resetsAt }) => !resetsAt || resetsAt * 1000 > now)
    .sort((first, second) => (first.resetsAt ?? Infinity) - (second.resetsAt ?? Infinity));

  const icon = (
    <ComposerAgentIcon
      agent={{ name: expanded && agent ? agent : harness, harness }}
      className="size-[18px]"
    />
  );
  const fallback =
    cost !== null ? (
      formatSessionCostUsd(cost)
    ) : (
      <span role="img" aria-label="Usage unavailable" title="Usage unavailable">
        <AlertTriangleIcon className="size-3.5 text-muted-foreground" aria-hidden="true" />
      </span>
    );
  const windows = (expanded ? active : active.slice(0, 1)).map(
    ({ slot, windowLabel, resetsAt, used, nearLimit }) => (
      <span key={slot} className={cn("flex items-center gap-2", expanded && "flex-wrap")}>
        <span className="min-w-6 text-muted-foreground">{windowLabel}</span>
        {used !== null && (
          <>
            <span
              aria-hidden="true"
              className={cn(
                "overflow-hidden rounded-full bg-foreground/20",
                expanded ? "h-[7px] min-w-12 flex-1" : "h-[5px] w-[46px]",
              )}
            >
              <span
                className={cn(
                  "block h-full rounded-full",
                  nearLimit ? "bg-warning-mark" : "bg-pink-400",
                )}
                style={{ width: `${used}%` }}
              />
            </span>
            <span
              className={cn(
                "font-medium",
                expanded && "min-w-16 text-right",
                nearLimit && "text-warning-strong",
              )}
            >
              {used}% used
            </span>
          </>
        )}
        {(expanded || !resetsAt || used === null) && (
          <span
            className={cn(
              "text-muted-foreground",
              expanded && "ml-auto min-w-40 text-right text-xs",
            )}
          >
            {resetsAt
              ? `Resets ${formatMessageTimestamp(resetsAt, new Date(now))}`
              : " (no reset time)"}
          </span>
        )}
      </span>
    ),
  );

  const nearLimit = active.some((window) => window.nearLimit);
  if (!expanded) {
    return (
      <span
        title={title ? `${label} · ${title}` : label}
        className="flex shrink-0 items-center gap-2 px-4"
      >
        {icon}
        <span className="sr-only">{label}</span>
        {windows.length ? windows : fallback}
        {nearLimit && (
          <span role="img" aria-label="Near limit" title="Near limit">
            <AlertTriangleIcon className="size-3.5 text-warning-strong" aria-hidden="true" />
          </span>
        )}
      </span>
    );
  }
  return (
    <li title={title ?? label} className="space-y-1.5 py-3">
      <div className="flex items-center gap-2 text-sm font-semibold">
        {icon}
        <span className="truncate">
          {label}
          {multiple && ` · ${title}`}
        </span>
        {idle && (
          <span className="text-xs font-normal text-muted-foreground" role="status">
            {idle === "loading"
              ? "Refreshing…"
              : snapshot && active.length
                ? `Checked ${formatMessageTimestamp(snapshot.observedAt, new Date(now))}`
                : snapshot && !fresh
                  ? "Out of date"
                  : "Unavailable"}
          </span>
        )}
        {nearLimit && (
          <Badge className="rounded-md bg-warning/15 text-xs text-warning-strong">Near limit</Badge>
        )}
        {!windows.length && (
          <span className="ml-auto flex items-center gap-5 whitespace-nowrap">
            {cost !== null && (
              <span className="text-xs font-normal text-muted-foreground">Session cost</span>
            )}
            {fallback}
          </span>
        )}
      </div>
      {windows}
    </li>
  );
}

function usageOwner() {
  const identity = getIdentityStatus();
  return identity.kind === "signedIn" ? (identity.userId ?? "local") : null;
}

function noSubscription() {
  return () => {};
}

/** One spot per harness. Session costs can already include sub-agents. */
export function UsageBar() {
  const snapshot = useSyncExternalStore(subscribe, liveSessions, liveSessions);
  const liveEntries = JSON.parse(snapshot) as UsageEntry[];
  // A native child can report its parent's agent and a generic harness.
  const wrappers = useQueries({
    queries: liveEntries.map(({ id }) => ({
      ...sessionQueryOptions(id),
      enabled: false,
      select: (session: Session) => session.labels?.[WRAPPER_LABEL_KEY],
    })),
  });
  const sessions = liveEntries.map((entry, index) => {
    const child = nativeCodingAgentForSubagentWrapper(wrappers[index]?.data);
    return child ? { ...entry, harness: child.harness, agent: null } : entry;
  });
  const activeId = useChatStore((state) => state.conversationId);
  const { data: hosts = [] } = useHosts({ enabled: false });
  const selectedId = useChatStore((state) => state.sessionHostId);
  const selected = selectedId
    ? hosts.find((host) => host.host_id === selectedId)
    : !activeId && hosts.length === 1
      ? hosts[0]
      : undefined;
  const viewer = useSyncExternalStore(
    selected?.idle_usage_connection ? subscribeIdentity : noSubscription,
    usageOwner,
  );
  const target =
    selected?.idle_usage_connection &&
    selected.status === "online" &&
    viewer &&
    selected.owner === viewer
      ? selected
      : undefined;
  const providers = useIdleUsageProviders();
  const supported = useUsageHarnesses(sessions.length > 0 || !!target);
  const labels = useHarnessLabels(sessions.length > 0);
  if (!supported) return null;

  const harnesses = new Set(sessions.map((session) => session.harness));
  for (const host of hosts) {
    for (const [id, ready] of Object.entries(host.configured_harnesses ?? {})) {
      if (ready !== true || id === "acp") continue;
      // Host reports include aliases and can default unknown spellings to ready.
      const native = nativeCodingAgentForHarness(id);
      if (native || supported.has(id) || Object.hasOwn(labels, id) || id.startsWith("acp:")) {
        harnesses.add(native?.harness ?? id);
      }
    }
  }
  if (!harnesses.size) return null;

  const groups = [...harnesses].sort().map((harness) => {
    const entries = sessions.filter((session) => session.harness === harness);
    if (!entries.length) entries.push({ id: null, harness, agent: null });
    const native = nativeCodingAgentForHarness(harness);
    const name = native?.displayName ?? labels[harness] ?? harness;
    return entries.map((session) => {
      const root = session.agent && agentRootName(session.agent);
      const display = root && root !== native?.agentName && capitalizeAgentName(root);
      const label = display && display !== name ? `${display} (${name})` : name;
      const candidate = providers[harness];
      const account = target?.harness_accounts?.[candidate];
      const provider =
        !session.id &&
        candidate &&
        supported.has(harness) &&
        target?.configured_harnesses?.[harness] === true &&
        !target.gateway_inference?.[harness] &&
        !account?.expired &&
        (!account || account.kind === "chatgpt" || account.kind === "subscription")
          ? candidate
          : undefined;
      return {
        session,
        label,
        multiple: entries.length > 1,
        supported: supported.has(harness),
        provider,
      };
    });
  });
  const idleRows = target ? groups.flat().filter((row) => row.provider) : [];
  // Unmount pending reads and snapshots whenever their source or idle slots change.
  const scope =
    target &&
    JSON.stringify([
      getOmnigentServerIdentity(),
      target.host_id,
      target.owner,
      target.idle_usage_connection,
      target.harness_accounts,
      idleRows.map(({ session, provider }) => [session.harness, provider]),
    ]);
  return (
    <UsageFooter
      key={scope}
      target={target}
      groups={groups}
      activeId={activeId}
      providers={new Set(idleRows.map(({ provider }) => provider!))}
    />
  );
}

function UsageFooter({
  target,
  groups,
  activeId,
  providers,
}: {
  providers: ReadonlySet<string>;
  target?: Host;
  groups: UsageRow[][];
  activeId: string | null;
}) {
  const [readings, setReadings] = useState<Record<string, IdleReading>>({});

  const [pending] = useState(() => new Set<AbortController>());
  useEffect(
    () => () => {
      for (const request of pending) request.abort();
    },
    [pending],
  );

  async function refresh(provider: string) {
    if (!target?.idle_usage_connection || target.owner !== usageOwner()) return;
    setReadings((old) => ({ ...old, [provider]: "loading" }));
    let reading: IdleReading = "unavailable";
    const request = new AbortController();
    pending.add(request);
    const timeout = setTimeout(() => request.abort(), 55_000);
    try {
      const response = await authenticatedFetch(
        `/v1/hosts/${encodeURIComponent(target.host_id)}/harnesses/${encodeURIComponent(provider)}/usage/refresh?connection=${encodeURIComponent(target.idle_usage_connection)}`,
        { method: "POST", retryRateLimited: true, signal: request.signal },
      );
      if (response.ok) {
        const { windows: raw, observed_at: observedAt } = await response.json();
        const windows = parseRateLimits(raw);
        if (
          windows &&
          Number.isSafeInteger(observedAt) &&
          observedAt > 0 &&
          observedAt <= Date.now() / 1000 + 30
        )
          reading = { windows, observedAt };
      }
    } catch {
      // Never display provider errors or keep an unverified prior login's reading.
    } finally {
      clearTimeout(timeout);
      pending.delete(request);
    }
    setReadings((old) => ({ ...old, [provider]: reading }));
  }

  return (
    <footer
      aria-label="Agent usage"
      className="min-w-0 shrink-0 border-t bg-sidebar pb-[env(safe-area-inset-bottom)]"
    >
      <Popover>
        <PopoverTrigger className="group flex h-[38px] w-full cursor-pointer items-center px-3 text-[13px] font-medium tabular-nums">
          <span className="flex items-center gap-1.5 rounded-md px-2.5 py-1 text-muted-foreground group-hover:bg-accent group-aria-expanded:bg-accent group-aria-expanded:text-foreground">
            Usage{" "}
            <ChevronDownIcon aria-hidden="true" className="size-4 group-aria-expanded:rotate-180" />
          </span>
          <span className="flex min-w-0 divide-x overflow-x-auto whitespace-nowrap">
            {groups.map((rows) => {
              // The registry orders live sessions from least to most recently viewed.
              const row =
                rows.find(({ session }) => session.id === activeId) ?? rows[rows.length - 1];
              return (
                <SessionUsage
                  key={row.session.harness}
                  {...row}
                  idle={row.provider ? readings[row.provider] : undefined}
                  expanded={false}
                />
              );
            })}
          </span>
        </PopoverTrigger>
        <PopoverContent
          side="top"
          align="start"
          alignOffset={14}
          sideOffset={12}
          collisionPadding={12}
          aria-label="Usage breakdown"
          className="max-h-(--radix-popover-content-available-height) w-[min(32rem,var(--radix-popover-content-available-width))] gap-0 rounded-2xl p-0 text-[13px] tabular-nums"
        >
          <div className="flex items-center justify-between border-b px-4 py-2.5">
            <span className="text-[15px] font-semibold">Usage</span>
            <span className="text-xs text-muted-foreground">Quota used</span>
          </div>
          {target && providers.size > 0 && (
            <div className="flex flex-wrap items-center gap-2 border-b bg-muted/30 px-4 py-2 text-xs">
              <span className="mr-auto truncate text-muted-foreground">{target.name}</span>
              {[...providers].map((provider) => (
                <button
                  type="button"
                  key={provider}
                  className="cursor-pointer rounded-md border bg-background px-2 py-1 font-medium hover:bg-accent disabled:opacity-50"
                  disabled={readings[provider] === "loading"}
                  onClick={() => void refresh(provider)}
                >
                  Refresh {capitalizeAgentName(provider)}
                </button>
              ))}
            </div>
          )}
          <ul className="divide-y overflow-y-auto px-4">
            {groups.flat().map((row) => (
              <SessionUsage
                key={row.session.id ?? `idle:${row.session.harness}`}
                {...row}
                idle={row.provider ? readings[row.provider] : undefined}
                expanded
              />
            ))}
          </ul>
        </PopoverContent>
      </Popover>
    </footer>
  );
}
