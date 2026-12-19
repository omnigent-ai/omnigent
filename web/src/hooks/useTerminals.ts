import { useEffect, useRef, useSyncExternalStore } from "react";
import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { authenticatedFetch } from "../lib/identity";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { isPageHiding } from "@/lib/pageLifecycle";
import { isTempConvId } from "@/lib/tempConversationId";
import { randomUUID } from "@/lib/randomUUID";
import {
  anyTerminalLaunching,
  clearClosedDuringLaunch,
  isClosedDuringLaunch,
  requestCloseDuringLaunch,
  setTerminalLaunching,
  subscribeTerminalLaunches,
  terminalInfoFromResource,
  terminalResourceId,
  terminalsQueryKey,
  type TerminalInfo,
} from "@/lib/terminals";
import { showToast } from "@/components/ui/toast";

export { terminalInfoFromResource, terminalsQueryKey, type TerminalInfo } from "@/lib/terminals";

/**
 * Stable tab-id for a terminal, used as the Tabs trigger value.
 *
 * Keyed off the opaque resource id so the tab survives any future
 * display-field changes (rename, metadata churn). Format is
 * ``terminal:<id>``.
 */
export function terminalTabKey(t: TerminalInfo): string {
  return `terminal:${t.id}`;
}

/**
 * Sentinel passed to `openTerminalsPanel` / `onExpand` when the panel
 * should open in list-only view with no terminal pre-selected.
 * The AppShell treats any non-null key as "panel open"; TerminalsPanel
 * treats a falsy key as "no active terminal".
 */
export const PANEL_NO_TERMINAL_KEY = "";

/**
 * Resource ids of the AGENT's own terminal — the pane behind the
 * connection pill's Terminal view, runner-created per session shape:
 * the embedded Omnigent REPL (``tui``/``main``) for SDK sessions,
 * and the vendor pane (``claude``/``main``, ``codex``/``main``,
 * ``pi``/``main``, ``cursor``/``main``, ``kiro``/``main``, ``goose``/``main``,
 * ``qwen``/``main``, ``antigravity``/``main``, or ``kimi``/``main``) for
 * native-wrapper sessions.
 * These are plumbing, not part of the session's shell inventory, and at most
 * one exists per session.
 *
 * Missing an entry here makes that pane read as a *user shell*: the
 * Chat/Terminal pill self-hides in Terminal view (``isShellView``), so the
 * user is stranded in the terminal with no way back to Chat, and the pane
 * leaks into the Shells inventory.
 */
export const AGENT_TERMINAL_IDS: ReadonlySet<string> = new Set([
  "terminal_tui_main",
  "terminal_claude_main",
  "terminal_codex_main",
  "terminal_opencode_main",
  "terminal_pi_main",
  "terminal_cursor_main",
  "terminal_kiro_main",
  "terminal_goose_main",
  "terminal_qwen_main",
  "terminal_antigravity_main",
  "terminal_kimi_main",
  "terminal_hermes_main",
  "terminal_devin_main",
]);

/**
 * Whether *terminalKey* (a :func:`terminalTabKey` value) addresses the
 * agent's own terminal rather than a user shell.
 *
 * :param terminalKey: Tab key, e.g. ``"terminal:terminal_bash_s1"``.
 * :returns: ``true`` for the agent terminal of any session shape.
 */
export function isAgentTerminalKey(terminalKey: string): boolean {
  for (const id of AGENT_TERMINAL_IDS) {
    if (terminalKey === `terminal:${id}`) return true;
  }
  return false;
}

/**
 * Find the session's agent terminal, excluding user-created shells.
 *
 * The Chat/Terminal view toggle must use this selector instead of the first
 * terminal in the resource list. A user shell can be the only cached row
 * briefly while the agent terminal is starting or reconciling; treating that
 * shell as a fallback duplicates it in the main viewport.
 */
/** Display label for a terminal, e.g. ``"zsh · u-abc123"``. */
export function terminalDisplayLabel(terminal: TerminalInfo): string {
  return terminal.session ? `${terminal.name} · ${terminal.session}` : terminal.name;
}

export function findAgentTerminal(terminals: TerminalInfo[]): TerminalInfo | null {
  return terminals.find((terminal) => AGENT_TERMINAL_IDS.has(terminal.id)) ?? null;
}

/**
 * Project the terminal list down to the session's *inventory* — the
 * shells shown as the rail's soft tabs and in the mobile Shells menu
 * entry / drawer.
 *
 * For terminal-first sessions (SDK and native alike) the agent's own
 * terminal is excluded: it is reachable through the pill's Terminal
 * view, and listing it as a shell ("main · tui" / "main · claude")
 * reads as a phantom entry. The pill's own surfaces
 * (``terminalsAvailable``, MainTerminalView) keep the full list so
 * the agent terminal stays openable.
 */
export function inventoryTerminals(
  terminals: TerminalInfo[],
  isTerminalFirst: boolean,
): TerminalInfo[] {
  if (!isTerminalFirst) return terminals;
  return terminals.filter((t) => !AGENT_TERMINAL_IDS.has(t.id));
}

// When each conversation's list last came from a complete runner answer. SSE
// deltas, soft-status answers and failed fetches never set it.
const completeTerminalListAt = new Map<string, number>();

// Share an online edge across observers in the same effect batch. The first
// invalidation must still replace a refetch started while the runner was down.
const onlineRefreshes = new WeakMap<QueryClient, Set<string>>();

function refreshOnlineTerminals(queryClient: QueryClient, conversationId: string) {
  let refreshed = onlineRefreshes.get(queryClient);
  if (!refreshed) {
    refreshed = new Set();
    onlineRefreshes.set(queryClient, refreshed);
    queueMicrotask(() => onlineRefreshes.delete(queryClient));
  }
  if (refreshed.has(conversationId)) return;
  refreshed.add(conversationId);
  void queryClient.invalidateQueries({ queryKey: terminalsQueryKey(conversationId) });
}

interface UseTerminalsResult {
  terminals: TerminalInfo[];
  isLoading: boolean;
  /** True while the authoritative list is (re)fetching; SSE may have filled it partially. */
  isFetching?: boolean;
  /**
   * Epoch ms of the last complete runner answer, 0 if none. Until then the list
   * may hold only SSE-delivered terminals; absent means "not known complete".
   */
  listCompleteAt?: number;
  error: Error | null;
}

/**
 * How often (ms) to re-poll the authoritative terminals endpoint while
 * the runner reports the agent terminal is spinning up but it is not visible.
 * Short enough that the Terminal-pill spinner clears within a couple
 * seconds of the terminal landing; only active during that window, so it
 * adds no steady-state polling.
 */
export const PENDING_RECONCILE_INTERVAL_MS = 2500;

/**
 * Decide the React Query ``refetchInterval`` for the terminals query.
 *
 * Returns :data:`PENDING_RECONCILE_INTERVAL_MS` only while the runner
 * reports the agent terminal is spinning up (*reconcileWhilePending*) and it
 * is not visible; ``false`` (no polling) the instant the agent terminal lands or
 * pending clears. A user shell does not satisfy the pending agent-terminal
 * launch and must not stop reconciliation.
 *
 * :param reconcileWhilePending: Whether the runner reports a terminal
 *     spinning up (``terminalPending``).
 * :param agentTerminalAvailable: Whether the agent terminal is in the cache.
 * :returns: Poll interval in ms, or ``false`` to disable polling.
 */
export function terminalsReconcileInterval(
  reconcileWhilePending: boolean,
  agentTerminalAvailable: boolean,
): number | false {
  return reconcileWhilePending && !agentTerminalAvailable ? PENDING_RECONCILE_INTERVAL_MS : false;
}

interface UseTerminalsOptions {
  /**
   * When ``true`` (the runner is auto-creating the agent terminal — see
   * ``terminalPending``), poll :func:`fetchTerminals` every
   * :data:`PENDING_RECONCILE_INTERVAL_MS` until the agent terminal appears.
   *
   * The query is otherwise fetch-once + live-SSE-delta driven. A single
   * missed ``session.resource.created`` delta (e.g. dropped through the
   * dbx-apps proxy before the SSE subscription opened, with the server's
   * best-effort snapshot-on-connect reconcile also timing out) would
   * otherwise leave the agent terminal absent — stranding the Terminal-pill
   * spinner on ``terminalPending && !terminalsAvailable`` until a manual
   * page refresh. This bounded reconcile poll self-heals that exact
   * window: it stops the instant the agent terminal lands (or pending clears).
   */
  reconcileWhilePending?: boolean;
}

// Status codes that mean "no terminal yet / runner not reachable" rather
// than a hard error: the runner may not be bound or online when the page
// first loads. We treat these as an empty list (the live SSE
// ``session.resource.created`` event fills it in once the terminal lands)
// instead of throwing, so React Query does not enter an error state.
const SOFT_TERMINAL_LIST_STATUSES = new Set([404, 409, 502, 503]);

/**
 * Fetch the current terminal resources for a conversation over HTTP.
 *
 * This is the authoritative snapshot the server builds from the
 * runner-side ``/resources/terminals`` list — the same source the SSE
 * snapshot-on-connect replays. It runs once on mount to seed the cache
 * so the Terminal pill reflects an already-running terminal on a fresh
 * load / refresh, and recovers the rail when a live
 * ``session.resource.created`` event was missed (connection hiccup,
 * event landing before the SSE subscription). Live deltas after mount
 * still arrive via SSE.
 *
 * The snapshot is requested in ascending creation order (the endpoint
 * defaults to ``desc``) so the seed matches the SSE delta semantics —
 * ``session.resource.created`` appends at the end of the cached list.
 * Without ``asc``, a page refresh after the agent launches a terminal
 * would flip the order (newest first), bumping the session's own
 * terminal (e.g. claude-native's ``claude/main``, always created
 * first) out of the first tab slot. ``limit=1000`` (the endpoint max)
 * keeps the oldest-first window from dropping the newest terminals on
 * sessions with more than the default page of 20.
 *
 * :param conversationId: Session/conversation identifier,
 *     e.g. ``"conv_abc123"``.
 * :returns: The mapped terminals, or an empty array when the runner is
 *     not yet reachable (see :data:`SOFT_TERMINAL_LIST_STATUSES`).
 * :raises Error: On a non-soft HTTP error status.
 */
export async function fetchTerminals(conversationId: string): Promise<TerminalInfo[]> {
  return (await fetchTerminalList(conversationId)) ?? [];
}

/**
 * How long a shell-list read may take, body included, before it fails. Longer than a shell tab's
 * wait, so a Try Again then joins the read, and the next one after it fails starts afresh.
 */
export const TERMINAL_LIST_TIMEOUT_MS = 30_000;

/** {@link fetchTerminals}, but null when the runner could not answer (a soft status). */
async function fetchTerminalList(conversationId: string): Promise<TerminalInfo[] | null> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      const error = new Error(`terminals fetch timed out after ${TERMINAL_LIST_TIMEOUT_MS} ms`);
      controller.abort(error);
      reject(error);
    }, TERMINAL_LIST_TIMEOUT_MS);
  });
  try {
    return await Promise.race([readTerminalList(conversationId, controller.signal), deadline]);
  } finally {
    clearTimeout(timer);
  }
}

async function readTerminalList(
  conversationId: string,
  signal: AbortSignal,
): Promise<TerminalInfo[] | null> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/terminals?order=asc&limit=1000`,
    { signal },
  );
  if (SOFT_TERMINAL_LIST_STATUSES.has(res.status)) return null;
  if (!res.ok) throw new Error(`terminals fetch failed: ${res.status} ${res.statusText}`);
  const json = (await res.json()) as { data?: unknown };
  const rows = Array.isArray(json.data) ? json.data : [];
  const out: TerminalInfo[] = [];
  for (const row of rows) {
    if (row && typeof row === "object") {
      const info = terminalInfoFromResource(row as Record<string, unknown>);
      if (info !== null) out.push(info);
    }
  }
  return out;
}

/**
 * Create (launch) a terminal for a conversation over HTTP.
 *
 * POSTs the server's terminal-create route, which gates the request on
 * the agent's declared ``terminals:`` names (400 otherwise) and
 * proxies the launch to the runner. The created terminal lands in the
 * same per-conversation registry the agent's ``sys_terminal_*`` tools
 * read, so it is immediately visible to the agent.
 *
 * :param conversationId: Session/conversation identifier,
 *     e.g. ``"conv_abc123"``.
 * :param terminal: Declared terminal name from the agent spec,
 *     e.g. ``"shell"`` (or a shell basename like ``"zsh"`` for a native
 *     session offering the host's installed shells).
 * :param sessionKey: Launch key, e.g. ``"u-ab12cd"``; a fresh one by default.
 * :returns: The created terminal mapped to :class:`TerminalInfo`.
 * :raises Error: When the server rejects the create (e.g. the agent
 *     has no terminal access) or the launch fails.
 */
export async function createTerminal(
  conversationId: string,
  terminal: string,
  sessionKey: string = newTerminalSessionKey(),
): Promise<TerminalInfo> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/terminals`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ terminal, session_key: sessionKey }),
    },
  );
  if (!res.ok) {
    let message = `terminal create failed: ${res.status} ${res.statusText}`;
    try {
      const body = (await res.json()) as { error?: { message?: string } };
      if (body.error?.message) message = body.error.message;
    } catch {
      // Non-JSON error body — keep the status-line message.
    }
    throw new Error(message);
  }
  const info = terminalInfoFromResource((await res.json()) as Record<string, unknown>);
  if (info === null) {
    throw new Error("terminal create returned an unrecognized resource shape");
  }
  return info;
}

/**
 * A fresh launch key, e.g. ``"u-ab12cd"``.
 *
 * Random so repeated clicks launch fresh terminals — the runner's launch is
 * idempotent per (terminal, session_key), so a fixed key would silently
 * return the same terminal every time.
 */
function newTerminalSessionKey(): string {
  return `u-${randomUUID().replace(/-/g, "").slice(0, 8)}`;
}

interface TerminalCreateRequest {
  terminal: string;
  sessionKey: string;
}

/** Callbacks for {@link useCreateTerminal}'s ``launch``. */
export interface TerminalLaunchCallbacks {
  /** The shell's tab can open; called at once, before the create returns. */
  onOpen?: (info: TerminalInfo) => void;
  /**
   * The create failed. *opened* is the terminal handed to ``onOpen`` early, if
   * any; it is already gone from the terminal list.
   */
  onError?: (error: Error, opened?: TerminalInfo) => void;
}

/**
 * Mutation hook around :func:`createTerminal`.
 *
 * On success the created terminal is merged into the terminals query
 * cache immediately (deduped by id), so the new tab appears without
 * waiting for the ``session.resource.created`` SSE round-trip — which
 * still arrives and dedupes as a no-op.
 *
 * ``launch`` is the UI entry point. It adds the terminal under its predicted
 * id and opens its tab at once. With the runner online the attach WebSocket
 * (``await_launch``) runs alongside the create; otherwise (runner asleep or
 * unknown, where the create may wake it) the tab shows "Starting shell…"
 * and attaches once the create returns. Only one launch per conversation
 * runs at a time across its entry points: ``isPending`` covers any launch in
 * flight there, and ``launch`` ignores a request while one is.
 *
 * :param conversationId: Session/conversation identifier.
 * :returns: TanStack mutation taking the declared terminal name, plus ``launch``.
 */
export function useCreateTerminal(conversationId: string) {
  const queryClient = useQueryClient();
  const runnerOnline = useSessionRunnerOnline(conversationId || undefined);
  const key = terminalsQueryKey(conversationId);
  const addToCache = (info: TerminalInfo) => {
    const current = queryClient.getQueryData<TerminalInfo[]>(key) ?? [];
    if (current.some((t) => t.id === info.id)) return;
    queryClient.setQueryData<TerminalInfo[]>(key, [...current, info]);
  };
  const removeFromCache = (terminalId: string) => {
    const current = queryClient.getQueryData<TerminalInfo[]>(key) ?? [];
    queryClient.setQueryData<TerminalInfo[]>(
      key,
      current.filter((t) => t.id !== terminalId),
    );
  };
  const mutation = useMutation({
    mutationFn: (request: string | TerminalCreateRequest) =>
      typeof request === "string"
        ? createTerminal(conversationId, request)
        : createTerminal(conversationId, request.terminal, request.sessionKey),
    // A shell the user closed while its create was in flight stays closed.
    onSuccess: (info) => {
      if (!isClosedDuringLaunch(info.id)) addToCache(info);
    },
  });
  // Every entry point (rail menu, shortcut, split controls) has its own hook
  // instance; this per-conversation flag keeps their launches from
  // overlapping, so a failed create's rollback never races another launch.
  const launchInFlight = useSyncExternalStore(subscribeTerminalLaunches, () =>
    anyTerminalLaunching(conversationId),
  );
  const launch = (terminal: string, callbacks: TerminalLaunchCallbacks = {}) => {
    if (anyTerminalLaunching(conversationId)) return;
    const sessionKey = newTerminalSessionKey();
    const predicted: TerminalInfo = {
      id: terminalResourceId(terminal, sessionKey),
      name: terminal,
      session: sessionKey,
      running: true,
    };
    setTerminalLaunching(predicted.id, runnerOnline === true ? "attach" : "wait", conversationId);
    addToCache(predicted);
    callbacks.onOpen?.(predicted);
    mutation
      .mutateAsync({ terminal, sessionKey })
      .then((info) => {
        if (isClosedDuringLaunch(predicted.id)) {
          // Closed before the create returned: the DELETE was deferred to now.
          removeFromCache(info.id);
          deleteTerminal(conversationId, info.id)
            .catch(() => {
              // The shell survived: list it again so the user can retry the close.
              clearClosedDuringLaunch(predicted.id);
              addToCache(info);
              showToast("Couldn't close the shell — it's still running.", { duration: 0 });
            })
            .finally(() => clearClosedDuringLaunch(predicted.id));
          return;
        }
        if (info.id === predicted.id) {
          // Keep the tab's slot and take the server's fields over the
          // prediction, without dropping list-only fields (the direct-attach
          // URL) a list refresh may have added meanwhile.
          const current = queryClient.getQueryData<TerminalInfo[]>(key) ?? [];
          queryClient.setQueryData<TerminalInfo[]>(
            key,
            current.map((t) =>
              t.id === info.id
                ? { ...t, ...info, directAttachUrl: info.directAttachUrl ?? t.directAttachUrl }
                : t,
            ),
          );
          return;
        }
        removeFromCache(predicted.id);
        callbacks.onOpen?.(info);
      })
      .catch((error: unknown) => {
        clearClosedDuringLaunch(predicted.id);
        // A page going away cuts the create off, but the shell may exist; leave its tab saved.
        if (isPageHiding()) return;
        removeFromCache(predicted.id);
        callbacks.onError?.(error instanceof Error ? error : new Error(String(error)), predicted);
      })
      .finally(() => setTerminalLaunching(predicted.id, null));
  };
  return { ...mutation, isPending: mutation.isPending || launchInFlight, launch };
}

/**
 * Delete (kill) a terminal for a conversation over HTTP.
 *
 * Issues DELETE on the terminal resource route, which the server proxies to
 * the runner to terminate the PTY and drop the resource. The removal is also
 * broadcast as a ``session.resource.deleted`` SSE delta that prunes the
 * terminal from the query cache — so the tab closes even for callers that
 * don't touch the cache themselves.
 *
 * :param conversationId: Session/conversation identifier.
 * :param terminalId: Opaque terminal resource id (NOT the ``terminal:`` tab
 *     key), e.g. ``"terminal_bash_s1"``.
 * :raises Error: When the server rejects the delete (a 404 is treated as
 *     success — the goal state, "no such terminal", already holds).
 */
export async function deleteTerminal(conversationId: string, terminalId: string): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/terminals/${encodeURIComponent(terminalId)}`,
    { method: "DELETE" },
  );
  if (!res.ok && res.status !== 404) {
    throw new Error(`terminal delete failed: ${res.status} ${res.statusText}`);
  }
}

/**
 * Mutation hook around :func:`deleteTerminal`.
 *
 * On success the terminal is removed from the query cache immediately (by
 * id), so its soft tab closes without waiting for the
 * ``session.resource.deleted`` SSE round-trip (which still arrives and
 * dedupes as a no-op).
 *
 * :param conversationId: Session/conversation identifier.
 * :param options: ``reportsFailure: false`` leaves a failed close for the caller to report,
 *   such as a surface that names the shells one close couldn't end in a single message.
 * :returns: TanStack mutation taking the terminal resource id.
 */
export function useDeleteTerminal(
  conversationId: string,
  { reportsFailure = true }: { reportsFailure?: boolean } = {},
) {
  const queryClient = useQueryClient();
  return useMutation({
    // A shell still being created has nothing to DELETE yet: its launch
    // deletes it once the create returns.
    mutationFn: async (terminalId: string) => {
      if (requestCloseDuringLaunch(terminalId)) return;
      await deleteTerminal(conversationId, terminalId);
    },
    onSuccess: (_result, terminalId) => {
      const key = terminalsQueryKey(conversationId);
      const current = queryClient.getQueryData<TerminalInfo[]>(key) ?? [];
      queryClient.setQueryData<TerminalInfo[]>(
        key,
        current.filter((t) => t.id !== terminalId),
      );
    },
    // The kill round-trips to the runner and can fail (offline runner, 403 for
    // a non-editor, 500). Surface it — otherwise the tab silently reappears
    // once ``isPending`` clears and the user has no idea the shell survived.
    onError: () => {
      if (reportsFailure) {
        showToast("Couldn't close the shell — it's still running.", { duration: 0 });
      }
    },
  });
}

/**
 * Live terminals for a conversation.
 *
 * Two sources feed the same query cache, keyed by ``terminalsQueryKey``:
 *
 * 1. An authoritative HTTP seed (:func:`fetchTerminals`) that runs once
 *    on mount. This makes the Terminal pill reflect an already-running
 *    terminal on a fresh load / refresh, and self-heals the rail if a
 *    live ``session.resource.created`` event was missed (connection
 *    hiccup, or the event landing before the SSE subscription opened).
 *    Without it the pill could stay gray indefinitely despite a running
 *    terminal — there was previously no HTTP fallback or poll.
 * 2. Live SSE ``session.resource.{created,deleted}`` deltas, which the
 *    chatStore handler patches in via ``setQueryData``. These arrive
 *    from snapshot-on-connect, the REST endpoint
 *    (``POST /resources/terminals``), and the agent tools
 *    (``sys_terminal_launch`` / ``sys_terminal_close``) that the AP
 *    relay republishes onto the stream.
 *
 * ``staleTime: Infinity`` keeps the seed from refetching and clobbering
 * SSE-written data. To avoid dropping a terminal that an SSE event added
 * to the cache while the seed fetch was in flight, the ``queryFn`` unions
 * the fetched list with whatever is already cached, deduped by id.
 */
export function useTerminals(
  rawConversationId: string | null,
  options?: UseTerminalsOptions,
): UseTerminalsResult {
  // A `temp:*` id is a client-only routing token (navigate-first new-chat
  // window) with no server session — normalize it to null so no fetch/poll
  // hits `/v1/sessions/temp:*/resources/terminals`, by construction.
  const conversationId = isTempConvId(rawConversationId) ? null : rawConversationId;
  const queryClient = useQueryClient();
  const reconcileWhilePending = options?.reconcileWhilePending ?? false;
  // The terminal list is SSE-primary: live `session.resource.{created,deleted}`
  // deltas (plus the mount seed) ARE the list, so a terminal becomes openable
  // the instant its `created` event lands — no waiting on the runner-liveness
  // poll. The `/health` poll (`runnerOnline`) is only a *corrector* for the
  // statuses the SSE stream can't deliver, applied on its liveness edges in the
  // effect below — it never continuously masks the SSE-driven list. Runner
  // liveness is poll-driven (the real-time push was removed upstream), so a
  // continuous mask would read stale-`false` during a cold/relaunch boot and
  // wrongly hide a terminal the SSE just delivered.
  const runnerOnline = useSessionRunnerOnline(conversationId ?? undefined);
  const { data, isLoading, isFetching, error } = useQuery({
    queryKey:
      conversationId === null
        ? ["conversation", null, "terminals"]
        : terminalsQueryKey(conversationId),
    queryFn: async () => {
      const key = terminalsQueryKey(conversationId!);
      const list = await fetchTerminalList(conversationId!);
      if (list !== null) completeTerminalListAt.set(conversationId!, Date.now());
      const fetched = list ?? [];
      // Union with any SSE-written entries already in the cache so a
      // ``session.resource.created`` that raced the fetch is not lost.
      // Fetched rows win on id collision (they are the fresher snapshot).
      const byId = new Map<string, TerminalInfo>();
      for (const t of queryClient.getQueryData<TerminalInfo[]>(key) ?? []) byId.set(t.id, t);
      for (const t of fetched) byId.set(t.id, t);
      // A shell closed while its create was in flight stays closed; its
      // launch deletes it once the create returns.
      return [...byId.values()].filter((t) => !isClosedDuringLaunch(t.id));
    },
    enabled: conversationId !== null,
    staleTime: Infinity,
    // One light retry covers a transient network blip during the
    // initial load without hammering an unreachable runner.
    retry: 1,
    // Self-heal a missed ``session.resource.created`` while a terminal is
    // spinning up: poll the authoritative endpoint until the agent pane
    // appears, then stop. User shells are unrelated and do not satisfy it.
    refetchInterval: (query) =>
      terminalsReconcileInterval(
        reconcileWhilePending,
        findAgentTerminal(query.state.data ?? []) !== null,
      ),
  });
  // The poll corrects the SSE-driven list ONLY on runner-liveness edges — it
  // never masks continuously. Two corrections, both keyed off the edge so a
  // stale-`false` read during boot (before the runner has ever been seen up)
  // can't wipe a terminal the SSE just delivered:
  //
  //   - `→ true` (came online): re-read the authoritative endpoint to pick up
  //     a `session.resource.created` the SSE may have dropped. The queryFn
  //     unions, so a live SSE entry is never lost — this is purely additive.
  //   - `true → false` (confirmed stop): the runner's PTYs are gone, but a
  //     stop emits no `session.resource.deleted`, so the SSE list would keep
  //     showing dead terminals. Clear them. Gated on the *was-online* edge so
  //     it fires for a real stop, not for the cold-boot `undefined → false`
  //     window (where the runner is on its way up and a terminal may already
  //     have arrived via SSE).
  const wasRunnerOnline = useRef<boolean | undefined>(undefined);
  useEffect(() => {
    if (conversationId !== null) {
      if (runnerOnline === true && wasRunnerOnline.current !== true) {
        refreshOnlineTerminals(queryClient, conversationId);
      } else if (runnerOnline === false && wasRunnerOnline.current === true) {
        onlineRefreshes.get(queryClient)?.delete(conversationId);
        completeTerminalListAt.delete(conversationId);
        queryClient.setQueryData<TerminalInfo[]>(terminalsQueryKey(conversationId), []);
      }
    }
    wasRunnerOnline.current = runnerOnline;
  }, [conversationId, runnerOnline, queryClient]);
  return {
    // SSE-primary: the list is whatever the cache holds (seed + live deltas,
    // corrected on poll edges above). No continuous runner-online mask.
    terminals: data ?? [],
    isLoading,
    isFetching,
    listCompleteAt: conversationId === null ? 0 : (completeTerminalListAt.get(conversationId) ?? 0),
    error: (error as Error | null) ?? null,
  };
}
