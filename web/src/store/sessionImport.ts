// Module-scope store for the in-flight local session import, so the sidebar
// can show it and the Settings panel can pick it back up after a remount.

import type { QueryClient } from "@tanstack/react-query";
import { create } from "zustand";
import { markConversationRead } from "@/hooks/useUnseenConversations";
import {
  ApiError,
  getSessionSlim,
  importErrorFromException,
  importLocalSessions,
  type ImportedSessionRef,
  type ImportErrorInfo,
  type ImportProgress,
  type ImportSourceSelector,
  type LocalImportResult,
} from "@/lib/sessionsApi";
import { reloadConversation } from "@/store/chatStore";

export interface SessionImportRequest {
  hostId: string;
  source: ImportSourceSelector;
  limit: number;
  /** Import one known harness session instead of the recent ones. */
  sessionId?: string;
  /** Replace an earlier import of `sessionId` with its current transcript. */
  force?: boolean;
  /** Resolved display name of the chosen host, for an offline-import message. */
  hostName?: string | null;
}

// Import codes that mean the picker's view of the host is stale: refetch the
// host list so an offline machine drops out instead of failing again.
const HOST_STALE_IMPORT_CODES = new Set([
  "host_offline",
  "host_unreachable",
  "host_disconnected",
  "host_unresponsive",
]);

/** Whether an import error should refresh the host list. */
function hostListLooksStale(error: ImportErrorInfo, thrown: unknown): boolean {
  if (error.code !== null) return HOST_STALE_IMPORT_CODES.has(error.code);
  // A server that predates import codes sends its "host is offline" as a bare 409.
  return thrown instanceof ApiError && thrown.status === 409;
}

interface SessionImportState {
  /** True from the Import click until the stream settles with a result or error. */
  importing: boolean;
  importedCount: number;
  /** Sessions imported this run, in arrival order; drives the inline list. */
  streamed: ImportedSessionRef[];
  /** Latest `progress` event, for the "7 of 20" line; null before the first one. */
  progress: ImportProgress | null;
  request: SessionImportRequest | null;
  result: LocalImportResult | null;
  /** Why the whole import stopped; null while running or on a clean finish. */
  error: ImportErrorInfo | null;
  /** Run one import; resolves when the stream settles. Ignored while one is in flight. */
  start: (request: SessionImportRequest, queryClient: QueryClient) => Promise<void>;
}

// The server persists each session before its frame, so batches can refresh
// the sidebar without polling while the host is scanning or waiting.
const LIST_REFRESH_MS = 5000;

// Replacing is the user's own update, so it must not flag the session unread.
async function markReplacedSessionSeen(id: string): Promise<void> {
  try {
    // Use the server's timestamp; this client's clock can lag behind it.
    const session = await getSessionSlim(id);
    markConversationRead(id, session.updatedAt ?? session.createdAt);
  } catch {
    // Read state is cosmetic; the replacement itself already succeeded.
  }
}

export const useSessionImportStore = create<SessionImportState>((set, get) => ({
  importing: false,
  importedCount: 0,
  streamed: [],
  progress: null,
  request: null,
  result: null,
  error: null,
  start: async (request, queryClient) => {
    if (get().importing) return;
    set({
      importing: true,
      importedCount: 0,
      streamed: [],
      progress: null,
      request,
      result: null,
      error: null,
    });
    let refresh: ReturnType<typeof setTimeout> | undefined;
    let refreshing = false;
    let dirty = false;
    let settled = false;
    const scheduleRefresh = () => {
      if (settled || refreshing || refresh !== undefined || !dirty) return;
      refresh = setTimeout(() => {
        refresh = undefined;
        dirty = false;
        refreshing = true;
        void queryClient.invalidateQueries({ queryKey: ["conversations"] }).finally(() => {
          refreshing = false;
          scheduleRefresh();
        });
      }, LIST_REFRESH_MS);
    };
    // Why the whole import stopped: a stream `error`, a dropped connection, or a
    // pre-stream HTTP error. Kept alongside whatever partial tally arrived.
    let importError: ImportErrorInfo | null = null;
    let thrown: unknown = null;
    try {
      const { hostId, source, limit, sessionId } = request;
      const force = sessionId !== undefined && request.force === true;
      const seenMarks: Promise<void>[] = [];
      const onSession = (session: ImportedSessionRef) => {
        set((state) => ({
          importedCount: state.importedCount + 1,
          streamed: [...state.streamed, session],
        }));
        dirty = true;
        scheduleRefresh();
        // A replaced session keeps its id, so cached copies of the old transcript must go.
        if (force) {
          reloadConversation(session.id).catch(() => {
            // The replacement succeeded; opening the session again reloads it.
          });
          void queryClient.invalidateQueries({ queryKey: ["session", session.id] });
          seenMarks.push(markReplacedSessionSeen(session.id));
        }
      };
      const result = await importLocalSessions(hostId, source, limit, onSession, sessionId, {
        onProgress: (progress) => set({ progress }),
        ...(force ? { force: true } : {}),
      });
      await Promise.all(seenMarks);
      set({ result });
      importError = result.error;
    } catch (e) {
      thrown = e;
      importError = importErrorFromException(e, { hostName: request.hostName ?? null });
    } finally {
      settled = true;
      clearTimeout(refresh);
      set({ error: importError, importing: false });
    }
    if (importError !== null && hostListLooksStale(importError, thrown)) {
      void queryClient.invalidateQueries({ queryKey: ["hosts"] });
    }
    // Newly imported sessions land in the sidebar list.
    await queryClient.invalidateQueries({ queryKey: ["conversations"] });
  },
}));
