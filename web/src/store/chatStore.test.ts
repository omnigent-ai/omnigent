// Guards chat transport and recovery, including request budgets across browser visibility changes.
import { useRunnerHealth } from "@/hooks/useRunnerHealth";
import { useSessionJournal } from "@/hooks/useSessionJournal";
import { journalEntry, journalPage } from "@/test/journalFixtures";
import * as answeredSessionRefresh from "@/lib/answeredSessionRefresh";
import * as capabilities from "@/lib/capabilities";
import type * as IdentityModule from "@/lib/identity";
import { sideChatSettingsMutationKey } from "@/lib/sideChat";
import { RATE_LIMITED_WAIT_MAX_MS } from "@/lib/rateLimitedRetry";
import { HOST_HOLD_RECHECK_MS } from "@/lib/hostHeldSends";

import { withUncommittedUserBubbles } from "@/components/chat/chatBubbleParts";
import { childSessionsQueryKey, type ChildSessionInfo } from "@/hooks/useChildSessions";
import type { Conversation } from "@/hooks/useConversations";
import { useSetConversationMuted } from "@/hooks/useConversations";
import type { TerminalInfo } from "@/hooks/useTerminals";
import { terminalsQueryKey } from "@/hooks/useTerminals";
import { getAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import * as sessionTimersApi from "@/lib/sessionTimersApi";
import type {
  AnyBlock,
  ElicitationBlock,
  ErrorBlock,
  TextDone,
  UserMessageBlock,
} from "@/lib/blocks";
import { orderedTranscriptItemIds } from "@/lib/blocks";
import type { ConversationItem, MessageItem } from "@/lib/conversationItems";
import type {
  McpServerStartup,
  SessionCreatedEvent,
  SessionInputConsumedEvent,
  SessionInterruptedEvent,
  SessionResourceCreatedEvent,
  SessionResourceDeletedEvent,
  SessionStatusEvent,
  SessionTerminalPendingEvent,
  StreamEvent,
  TerminalCommandEvent,
} from "@/lib/events";
import {
  setOmnigentHostConfig,
  type OmnigentAnalyticsEvent,
  type OmnigentBackgroundTaskKind,
  type OmnigentInteractionKind,
} from "@/lib/host";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import {
  SUBMIT_TIMEOUT_MS,
  getLocalElicitationResolutions,
  observeSessionPendingCounts,
} from "@/lib/localElicitationResolutions";
import { PRESENCE_IDLE_AFTER_MS } from "@/lib/presenceIdle";
import { RECONNECT_BASE_MS } from "@/lib/reconnectBackoff";
import { buildBubbles } from "@/lib/renderItems";
import { serializeReplyDraft, type StoredReplyDraft } from "@/lib/replyDraft";
import { clearSessionDrafts, getSessionDraft } from "@/lib/sessionDrafts";
import { getSessionHost, setSessionHost, setSessionParent } from "@/lib/sessionHost";
import { clearSessionMuteState, MUTED_LABEL_KEY } from "@/lib/sessionMute";
import {
  getSessionSlim,
  INITIAL_WINDOW_ITEMS,
  OLDER_HISTORY_PAGE_ITEMS,
  SESSION_HISTORY_PAGE_SIZE,
  updateSession,
} from "@/lib/sessionsApi";
import { SSE_STALL_TIMEOUT_MS } from "@/lib/sse";
import { noteRateLimited, resetRateLimitWindowForTests } from "@/lib/throttleWindow";
import {
  clearClosedDuringLaunch,
  requestCloseDuringLaunch,
  setTerminalLaunching,
} from "@/lib/terminals";
import {
  clearUnsentSends,
  peekQueuedSends,
  peekUnsentSend,
  peekUnsentSends,
  rememberQueuedSends,
  rememberUnsentSend,
} from "@/lib/unsentSends";
import { QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { Toaster, toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS,
  ACTIVE_SESSION_STATUS_RECONCILE_TIMEOUT_MS,
  beginLocalConversation,
  bindConversationForTest,
  consumePendingInitialPrompt,
  handleSessionEvent,
  hydrateLocalConversation,
  initChatStore,
  isTempConvId,
  onPendingInitialPrompt,
  pumpStreamEvents,
  reconcileCommittedItems,
  releaseConversation,
  restoredSendDraftUnchanged,
  returnPendingInitialPrompt,
  SANDBOX_HOLD_RETRY_MS,
  SESSION_READ_TIMEOUT_MS,
  setPendingInitialPrompt,
  SSE_MAX_STREAM_AGE_MS,
  SSE_STALE_RECYCLE_MS,
  startStreamPump,
  takeFailedSendDraft,
  useChatStore,
  type ChatState,
  type ConversationState,
  type FrameScheduler,
  type PendingUserMessage,
  type QueuedMessage,
} from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import { markSessionCreated, resetInteractionTelemetryForTests } from "./interactionTelemetry";
import { setStreamSlotManagerForTest } from "./streamSlots";
import { useTerminalActivityStore } from "./terminalActivity";

import {
  assistantMessage,
  client,
  conv,
  defaultFetchHandler,
  elicitationBlock,
  fetchMock,
  holdNextSessionSnapshot,
  makeFakeSlotManager,
  mockResponse,
  pushableStream,
  readConversationRows,
  regionSignature,
  saveRegionDraft,
  seedConversationsCache,
  seedPendingElicitations,
  seedPendingInputs,
  seedSession,
  seedSessionItems,
  sessionCostControlOverrides,
  sessionLabels,
  sessionMcpStartup,
  sessionSnapshots,
  sessionSubagentRoutingOverrides,
  sessionTerminalPending,
  sse,
  tick,
  userMessage,
  type StreamSink,
} from "./chatStore.testHarness";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

/** Stub whether the session a viewer was moved on from had a loop to stop. */
function stubLoopStop(hadLoop: boolean | Error, loopSupport: boolean | null = true) {
  const serverInfo = vi.spyOn(capabilities, "getCachedServerInfo").mockReturnValue({
    ...capabilities.FALLBACK_SERVER_INFO,
    session_loops: loopSupport ?? undefined,
    session_loop_creation: false,
  });
  const stop = vi.spyOn(sessionTimersApi, "stopSupersededSessionLoop");
  if (hadLoop instanceof Error) stop.mockRejectedValue(hadLoop);
  else stop.mockResolvedValue(hadLoop);
  const info = vi.spyOn(toast, "info").mockReturnValue("loop-stopped");
  onTestFinished(() => {
    stop.mockRestore();
    info.mockRestore();
    serverInfo.mockRestore();
  });
  return { stop, info };
}

let exerciseHiddenPolling: (reducedPolling: boolean, deferred: boolean) => Promise<void>;

// Run the cold-load journey first: the real capability probe caches one boot response.
describe("chatStore — deferred polling capabilities", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });
  it("applies hidden-tab policy when initial capabilities resolve after consumers start", async () => {
    await exerciseHiddenPolling(true, true);
  });
});

describe("chatStore — handleSessionEvent (session.* events)", () => {
  // These cases call `handleSessionEvent` directly, without the stream that
  // normally names the delivering conversation. Bind `conv_abc` — the id their
  // events carry — so a write lands on the active conversation exactly as it
  // would in production. Cases that assert the cross-conversation guard
  // deliberately bind something else, or name another conversation in the event.
  beforeEach(() => {
    useChatStore.setState({ conversationId: "conv_abc" });
  });

  describe("session.presence", () => {
    it("replaces the viewer list wholesale for the bound conversation", () => {
      useChatStore.setState({
        conversationId: "conv_abc",
        viewers: [{ userId: "stale@example.com", idle: false }],
      });
      handleSessionEvent({
        type: "session_presence",
        conversationId: "conv_abc",
        viewers: [
          { userId: "alice@example.com", joinedAt: "2026-06-10T17:00:00Z", idle: false },
          { userId: "bob@example.com", idle: true },
        ],
      });
      // Full-state protocol: the stale viewer must be GONE, not merged —
      // a merge here means leave events can never clear anyone.
      expect(useChatStore.getState().viewers).toEqual([
        { userId: "alice@example.com", joinedAt: "2026-06-10T17:00:00Z", idle: false },
        { userId: "bob@example.com", idle: true },
      ]);
    });

    it("ignores a presence frame from a switched-away conversation", () => {
      useChatStore.setState({
        conversationId: "conv_current",
        viewers: [],
      });
      handleSessionEvent({
        type: "session_presence",
        conversationId: "conv_other",
        viewers: [{ userId: "alice@example.com", idle: false }],
      });
      // A late frame from the previous session's still-draining stream
      // must not paint the new session's header with foreign viewers.
      expect(useChatStore.getState().viewers).toEqual([]);
    });
  });

  describe("session.superseded", () => {
    it("records the redirect target for the bound conversation", () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_old",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
    });

    it("clears the superseded conversation's lingering optimistic bubble", () => {
      useChatStore.setState({
        conversationId: "conv_old",
        redirectToConversationId: null,
        pendingUserMessages: [
          { tempId: "pend_clear", content: [{ type: "input_text", text: "/clear" }] },
        ],
      });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_old",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      const state = useChatStore.getState();
      // The `/clear` never gets a session.input.consumed on conv_old (the
      // runner rotated away), so its bubble must be dropped here rather than
      // spinning forever.
      expect(state.pendingUserMessages).toEqual([]);
    });

    it("ignores a superseded frame from a switched-away conversation", () => {
      useChatStore.setState({ conversationId: "conv_current", redirectToConversationId: null });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_other",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      // A late frame from the previous session's still-draining stream must
      // not yank the user out of the conversation they're now viewing.
      expect(useChatStore.getState().redirectToConversationId).toBeNull();
    });

    it("ignores a self-target no-op", () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_old",
        targetConversationId: "conv_old",
        reason: "clear",
      });
      expect(useChatStore.getState().redirectToConversationId).toBeNull();
    });

    it.each(["clear", "rewind"] as const)(
      "stops the source session's loop after /%s and says so",
      async (reason) => {
        const { stop, info } = stubLoopStop(true);
        useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
        handleSessionEvent({
          type: "session_superseded",
          conversationId: "conv_old",
          targetConversationId: "conv_new",
          reason,
        });
        await vi.waitFor(() => expect(info).toHaveBeenCalledTimes(1));
        expect(stop).toHaveBeenCalledExactlyOnceWith("conv_old");
        expect(info.mock.calls[0]?.[0]).toBe(
          "The loop stopped when this chat moved to a new session. Run /loop again to restart it.",
        );
      },
    );

    it.each([
      ["the session had no loop", false],
      ["cleanup failed", new Error("Not Found")],
    ])("says nothing about a loop when %s", async (_, answer) => {
      const { stop, info } = stubLoopStop(answer);
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_old",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      await vi.waitFor(() => expect(stop).toHaveBeenCalledTimes(1));
      await tick();
      expect(info).not.toHaveBeenCalled();
      // The redirect never waits on it.
      expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
    });

    it.each([false, null])("redirects without loop cleanup when support is %s", async (support) => {
      const { stop, info } = stubLoopStop(true, support);
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_old",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      await tick();
      expect(stop).not.toHaveBeenCalled();
      expect(info).not.toHaveBeenCalled();
      expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
    });

    it("leaves a loop alone in a session the viewer is not being moved on from", async () => {
      const { stop } = stubLoopStop(true);
      useChatStore.setState({ conversationId: "conv_current", redirectToConversationId: null });
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_other",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      await tick();
      expect(stop).not.toHaveBeenCalled();
    });
  });

  describe("clearContext", () => {
    /** Answer the clear POST with *body* once *acknowledge* is called. */
    function answerClear(body: Record<string, unknown>): () => void {
      let acknowledge = () => {};
      const answered = new Promise<void>((resolve) => {
        acknowledge = resolve;
      });
      fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === "/v1/sessions/conv_old/events" && init?.method === "POST") {
          await answered;
          return mockResponse(body);
        }
        return defaultFetchHandler(input, init);
      });
      return acknowledge;
    }

    it.each(["clear", "compact"] as const)(
      "doesn't resend a refused %s, since a late one could act on newer work",
      async (type) => {
        useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
        const posts: string[] = [];
        fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input) === "/v1/sessions/conv_old/events" && init?.method === "POST") {
            posts.push(String(init.body));
            return new Response(
              JSON.stringify({ error: { code: "rate_limited", message: "Too many requests" } }),
              { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "1" } },
            );
          }
          return defaultFetchHandler(input, init);
        });

        const action =
          type === "clear"
            ? useChatStore.getState().clearContext()
            : useChatStore.getState().compact();
        await expect(action).rejects.toMatchObject({ status: 429 });

        expect(posts).toEqual([JSON.stringify({ type, data: {} })]);
      },
    );

    it("follows the new session when the live redirect was missed", async () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      answerClear({ queued: false, session_id: "conv_new" })();

      await useChatStore.getState().clearContext();

      expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
    });

    it("stays put when the user switched away before the clear was acknowledged", async () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      const acknowledge = answerClear({ queued: false, session_id: "conv_new" });

      const clearing = useChatStore.getState().clearContext();
      useChatStore.setState({ conversationId: "conv_other" });
      acknowledge();
      await clearing;

      expect(useChatStore.getState().redirectToConversationId).toBeNull();
    });

    it("does not redirect again after following the live redirect", async () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      const acknowledge = answerClear({ queued: false, session_id: "conv_new" });

      const clearing = useChatStore.getState().clearContext();
      handleSessionEvent({
        type: "session_superseded",
        conversationId: "conv_old",
        targetConversationId: "conv_new",
        reason: "clear",
      });
      // The page follows the redirect and consumes it.
      useChatStore.setState({ conversationId: "conv_new", redirectToConversationId: null });
      acknowledge();
      await clearing;

      expect(useChatStore.getState().redirectToConversationId).toBeNull();
    });

    it("keeps a live redirect still pending when the clear is acknowledged", async () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      const acknowledge = answerClear({ queued: false, session_id: "conv_new" });

      const clearing = useChatStore.getState().clearContext();
      // The live redirect lands first and has not been followed yet.
      useChatStore.setState({ redirectToConversationId: "conv_pending" });
      acknowledge();
      await clearing;

      expect(useChatStore.getState().redirectToConversationId).toBe("conv_pending");
    });

    it("leaves a native clear, which names no session, to its live redirect", async () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      answerClear({ queued: false })();

      await useChatStore.getState().clearContext();

      expect(useChatStore.getState().redirectToConversationId).toBeNull();
    });

    it.each([
      ["once, from the reply, when the live redirect was missed", false, 1],
      ["once more, to no effect, when the live redirect lands after the reply", true, 2],
    ])("reports the session's stopped loop %s", async (_, lateRedirect, asked) => {
      const { stop, info } = stubLoopStop(true);
      // A second ask finds the loop already stopped.
      stop.mockResolvedValueOnce(true).mockResolvedValue(false);
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      answerClear({ queued: false, session_id: "conv_new" })();

      await useChatStore.getState().clearContext();
      if (lateRedirect) {
        handleSessionEvent({
          type: "session_superseded",
          conversationId: "conv_old",
          targetConversationId: "conv_new",
          reason: "clear",
        });
      }
      await vi.waitFor(() => expect(stop).toHaveBeenCalledTimes(asked));
      await tick();

      expect(stop).toHaveBeenCalledWith("conv_old");
      expect(info).toHaveBeenCalledTimes(1);
    });

    it("says nothing about a loop for a clear the viewer switched away from", async () => {
      const { stop } = stubLoopStop(true);
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      const acknowledge = answerClear({ queued: false, session_id: "conv_new" });

      const clearing = useChatStore.getState().clearContext();
      useChatStore.setState({ conversationId: "conv_other" });
      acknowledge();
      await clearing;
      await tick();

      expect(stop).not.toHaveBeenCalled();
    });
  });

  describe("rewindToPrompt", () => {
    function answerRewind(response: Response): () => RequestInit | undefined {
      let sent: RequestInit | undefined;
      const base = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/sessions/conv_old/rewind")) {
          sent = init;
          return Promise.resolve(response.clone());
        }
        return base(input, init);
      });
      return () => sent;
    }

    it.each([false, true])(
      "restores the rewound prompt and warns if incomplete: %s",
      async (incomplete) => {
        onTestFinished(() => clearSessionDrafts());
        useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
        const sent = answerRewind(
          Response.json({
            session_id: "conv_new",
            prompt: "Add parser tests",
            attachments_incomplete: incomplete,
          }),
        );
        const warning = vi.spyOn(toast, "warning");
        onTestFinished(() => warning.mockRestore());

        await useChatStore.getState().rewindToPrompt("msg_second");

        if (incomplete) {
          expect(warning).toHaveBeenCalledExactlyOnceWith(
            "Some attachments couldn't be restored. Attach them again before sending.",
          );
        } else {
          expect(warning).not.toHaveBeenCalled();
        }
        expect(JSON.parse(String(sent()?.body))).toEqual({ item_id: "msg_second" });
        expect(getSessionDraft("conv_new")?.text).toBe("Add parser tests");
        expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
        expect(useChatStore.getState().rewindPrefill).toEqual({
          conversationId: "conv_new",
          text: "Add parser tests",
          files: [],
        });
      },
    );

    it.each([
      ["from its reply", null, 1],
      ["only once when the live redirect already did", "conv_new", 0],
    ])("reports the session's stopped loop %s", async (_, pending, asked) => {
      onTestFinished(() => {
        clearSessionDrafts();
        useChatStore.setState({ rewindPrefill: null });
      });
      const { stop, info } = stubLoopStop(true);
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: pending });
      answerRewind(Response.json({ session_id: "conv_new", prompt: "Add parser tests" }));

      await useChatStore.getState().rewindToPrompt("msg_second");
      await tick();

      expect(stop).toHaveBeenCalledTimes(asked);
      expect(info).toHaveBeenCalledTimes(asked);
      expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
    });

    it("stays put when the user switched away before the rewind was acknowledged", async () => {
      onTestFinished(() => {
        clearSessionDrafts();
        useChatStore.setState({ rewindPrefill: null });
      });
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      let acknowledge = () => {};
      const answered = new Promise<void>((resolve) => {
        acknowledge = resolve;
      });
      const base = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/sessions/conv_old/rewind")) {
          await answered;
          return Response.json({ session_id: "conv_new", prompt: "Add parser tests" });
        }
        return base(input, init);
      });

      const rewinding = useChatStore.getState().rewindToPrompt("msg_second");
      useChatStore.setState({ conversationId: "conv_other" });
      acknowledge();
      await rewinding;

      expect(useChatStore.getState().redirectToConversationId).toBeNull();
      // The new session still opens with the prompt when the user goes there.
      expect(getSessionDraft("conv_new")?.text).toBe("Add parser tests");
    });

    it("restores the prompt's attachments as the new session's own files", async () => {
      onTestFinished(() => {
        clearSessionDrafts();
        useChatStore.setState({ rewindPrefill: null });
      });
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      answerRewind(
        Response.json({
          session_id: "conv_new",
          prompt: "",
          attachments: [
            { type: "input_image", file_id: "file_fork_png", filename: "diagram.png" },
            // Carried inline (e.g. imported), with no stored file to copy.
            {
              type: "input_image",
              file_id: null,
              image_url: "data:image/png;base64,cGFzdGVk",
              filename: "pasted.png",
            },
            {
              type: "input_file",
              file_id: null,
              file_data: "data:application/pdf;base64,JVBERi0=",
              filename: "spec.pdf",
            },
            {
              type: "input_file",
              file_id: null,
              file_data: "data:text/plain;charset=utf-8;base64,aW5saW5l",
              filename: "inline.txt",
            },
            { type: "input_file", file_id: "file_fork_gone", filename: "gone.txt" },
            { type: "input_file", file_id: "file_fork_txt", filename: "notes.txt" },
          ],
        }),
      );
      const contents: Record<string, Response> = {
        file_fork_png: new Response("png", { headers: { "Content-Type": "image/png" } }),
        file_fork_gone: Response.json({ error: { code: "not_found" } }, { status: 404 }),
        file_fork_txt: new Response("notes", { headers: { "Content-Type": "text/plain" } }),
      };
      const uploads: string[] = [];
      const posted: unknown[] = [];
      const rewindFetch = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const fileId = url.match(
          /\/v1\/sessions\/conv_new\/resources\/files\/(\w+)\/content$/,
        )?.[1];
        if (fileId) return Promise.resolve(contents[fileId]!);
        if (url.endsWith("/resources/files")) {
          uploads.push(url);
          return mockResponse({
            id: `file_uploaded_${uploads.length}`,
            name: "inline",
            metadata: { filename: "inline", bytes: 6, created_at: 0 },
          });
        }
        if (url.endsWith("/v1/sessions/conv_new/events") && init?.method === "POST")
          posted.push(JSON.parse(String(init.body)));
        return rewindFetch(input, init);
      });

      const warning = vi.spyOn(toast, "warning");
      onTestFinished(() => warning.mockRestore());

      await useChatStore.getState().rewindToPrompt("msg_second");

      expect(warning).toHaveBeenCalledExactlyOnceWith(
        "Couldn't restore gone.txt to the composer. Attach again to send.",
      );
      const files = getSessionDraft("conv_new")?.files ?? [];
      expect(files.map((file) => [file.name, file.type])).toEqual([
        ["diagram.png", "image/png"],
        ["pasted.png", "image/png"],
        ["spec.pdf", "application/pdf"],
        ["inline.txt", "text/plain"],
        ["notes.txt", "text/plain"],
      ]);
      expect(await files[1]!.text()).toBe("pasted");
      expect(await files[2]!.text()).toBe("%PDF-");
      expect(await files[3]!.text()).toBe("inline");
      expect(await files[4]!.text()).toBe("notes");
      expect(useChatStore.getState().rewindPrefill?.files).toEqual(files);

      // Sending them reuses the new session's copies instead of uploading
      // again; only the inline image and documents, which had no copy, are uploaded.
      useChatStore.setState({ conversationId: "conv_new", abortController: new AbortController() });
      await useChatStore.getState().send("", "agent_xyz", files);
      expect(uploads).toEqual(Array(3).fill("/v1/sessions/conv_new/resources/files"));
      expect(JSON.stringify(posted)).toContain('"file_id":"file_fork_png"');
      for (const uploaded of ["file_uploaded_1", "file_uploaded_2", "file_uploaded_3"])
        expect(JSON.stringify(posted)).toContain(`"file_id":"${uploaded}"`);
      expect(JSON.stringify(posted)).toContain('"file_id":"file_fork_txt"');
    });

    it("leaves the view in place when the server refuses", async () => {
      useChatStore.setState({ conversationId: "conv_old", redirectToConversationId: null });
      answerRewind(
        Response.json(
          { error: { code: "invalid_input", message: "Stop the current turn first." } },
          { status: 400 },
        ),
      );

      await expect(useChatStore.getState().rewindToPrompt("msg_second")).rejects.toThrow();
      expect(useChatStore.getState().redirectToConversationId).toBeNull();
    });
  });

  describe("session.status", () => {
    it("updates sessionStatus from the event", () => {
      const event: SessionStatusEvent = {
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
      };
      handleSessionEvent(event);
      expect(useChatStore.getState().sessionStatus).toBe("running");
    });

    it("accepts the live-only 'waiting' state (snapshot can't carry it)", () => {
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "waiting",
      });
      expect(useChatStore.getState().sessionStatus).toBe("waiting");
    });

    it("keeps a saved send, labelled waiting, until the agent takes it", () => {
      const saved = {
        tempId: "temp_saved",
        content: [{ type: "input_text" as const, text: "queued" }],
        posted: true,
        pendingId: "pending_saved",
      };
      const bubbles = (pending: PendingUserMessage[]) =>
        withUncommittedUserBubbles([], pending, [], null);
      // A reload replays it from the snapshot's pending inputs, already waiting.
      expect(bubbles([{ ...saved, posted: undefined, replayed: true }])).toMatchObject([
        { waiting: true },
      ]);
      useChatStore.setState({
        conversationId: "conv_abc",
        sessionStatus: "running",
        status: "streaming",
        pendingUserMessages: [saved],
      });
      expect(bubbles([saved])[0]).not.toMatchObject({ waiting: true });
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      expect(bubbles(useChatStore.getState().pendingUserMessages)).toMatchObject([
        { waiting: true },
      ]);
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "item_saved",
        itemType: "message",
        data: { role: "user", content: saved.content },
        clearedPendingId: "pending_saved",
      });
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(useChatStore.getState().blocks.filter((b) => b.type === "user_message")).toHaveLength(
        1,
      );
      // A /loop run's replayed copy: its consumed event names no entry, so it settles by origin and content.
      useChatStore.setState({
        pendingUserMessages: [
          {
            tempId: "pending_loop",
            content: [{ type: "input_text" as const, text: "tick" }],
            replayed: true,
            origin: "loop",
          },
        ],
      });
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "item_loop",
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "tick" }], origin: "loop" },
      });
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(useChatStore.getState().blocks.filter((b) => b.type === "user_message")).toHaveLength(
        2,
      );
    });

    it("drops a replayed send that Stop cancelled, when idle follows the interrupt", () => {
      // Tab B reloaded while the send was queued; the snapshot replays it by its server id.
      useChatStore.setState({
        conversationId: "conv_abc",
        sessionStatus: "running",
        status: "streaming",
        pendingUserMessages: [
          {
            tempId: "pending_cancelled",
            content: [{ type: "input_text" as const, text: "queued" }],
            replayed: true,
          },
        ],
      });
      // Another tab pressed Stop: the server deleted the unsent input and emitted no receipt.
      handleSessionEvent({ type: "session_interrupted", requestedAt: 0 });
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    });

    it.each([
      {
        agentName: "claude-native-ui (fork ag_old) (switch ag_current)",
        code: "native_turn_error",
        displayName: "Claude Code",
      },
      { agentName: "codex-native-ui", code: "codex_turn_error", displayName: "Codex" },
      { agentName: "polly (fork ag_copy)", code: "executor_error", displayName: "Polly" },
    ])(
      "surfaces one named turn error per $displayName response",
      ({ agentName, code, displayName }) => {
        useChatStore.setState({
          blocks: itemsToBlocks(
            ["codex_turn_1", "codex_turn_2"].map(
              (responseId) =>
                ({
                  ...assistantMessage(responseId, "Turn output"),
                  model: agentName,
                }) as MessageItem,
            ),
          ),
          boundAgentName: "a-different-current-agent",
        });
        const error = {
          code,
          message: "You've hit your usage limit.",
        };

        handleSessionEvent({
          type: "session_status",
          conversationId: "conv_abc",
          status: "failed",
          responseId: "codex_turn_1",
          error,
        });
        handleSessionEvent({
          type: "session_status",
          conversationId: "conv_abc",
          status: "failed",
          responseId: "codex_turn_1",
          error,
        });
        handleSessionEvent({
          type: "session_status",
          conversationId: "conv_abc",
          status: "failed",
          responseId: "codex_turn_2",
          error,
        });

        const errors = useChatStore.getState().blocks.filter((block) => block.type === "error");
        expect(errors).toHaveLength(2);
        expect(errors.map((block) => block.ctx.responseId)).toEqual([
          "codex_turn_1",
          "codex_turn_2",
        ]);
        for (const block of errors) {
          expect(block).toMatchObject({
            ...error,
            title: `${displayName} ran into an error during this turn.`,
          });
        }

        handleSessionEvent({
          type: "session_agent_changed",
          conversationId: "conv_abc",
          agentId: "ag_new",
          agentName: "pi-native-ui",
        });
        expect(useChatStore.getState().boundAgentName).toBe("pi-native-ui");
        expect(useChatStore.getState().blocks.filter((block) => block.type === "error")).toEqual(
          errors,
        );
      },
    );

    it.each([false, true])(
      "keeps an unowned status error generic (conflicting=%s)",
      (conflicting) => {
        const blocks = conflicting
          ? itemsToBlocks([
              {
                ...assistantMessage("old_turn", "Claude output"),
                model: "claude-native-ui",
              } as MessageItem,
              {
                ...assistantMessage("old_turn", "Codex output"),
                id: "second_speaker",
                model: "codex-native-ui",
              } as MessageItem,
            ])
          : [];
        useChatStore.setState({ blocks, boundAgentName: "codex-native-ui" });
        handleSessionEvent({
          type: "session_status",
          conversationId: "conv_abc",
          status: "failed",
          responseId: "old_turn",
          error: { code: "native_turn_error", message: "Delayed failure." },
        });
        const error = useChatStore.getState().blocks.find((block) => block.type === "error");
        expect(error?.message).toBe("Delayed failure.");
        expect(error?.title).toBeUndefined();
      },
    );

    it("idle clears local streaming when no active response will send response_end", () => {
      useChatStore.setState({
        status: "streaming",
        activeResponse: null,
        pendingUserMessages: [
          { tempId: "pend_policy_denied", content: [{ type: "input_text", text: "blocked" }] },
        ],
      });

      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "idle",
      });

      const state = useChatStore.getState();
      // INPUT policy DENY publishes running/idle without response_end or
      // session.input.consumed. Terminal status must therefore settle the
      // local streaming flag and drop the dangling optimistic bubble when
      // no active response exists.
      expect(state.status).toBe("idle");
      expect(state.pendingUserMessages).toEqual([]);
    });

    it("idle does NOT clear the optimistic bubble on a native-terminal session", () => {
      // Native (claude/codex-native) web messages aren't persisted at POST
      // time — they round-trip through the vendor TUI and reconcile via the
      // transcript forwarder's session.input.consumed event, which can arrive
      // AFTER a transient idle/failed (Claude cold-start on resume, runner
      // relaunch churn). Clearing the bubble here would drop it before its
      // consumed event lands, leaving a multi-second gap until the committed
      // item re-renders (the host-restart "bubble disappears" bug). The
      // consumed handler (+ server-side pending_inputs TTL) is the authority.
      useChatStore.setState({
        status: "streaming",
        activeResponse: null,
        isNativeTerminalSession: true,
        pendingUserMessages: [
          { tempId: "pend_native", content: [{ type: "input_text", text: "hi" }] },
        ],
      });

      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "idle",
      });

      const state = useChatStore.getState();
      // sessionStatus still tracks the event and local streaming still settles.
      expect(state.sessionStatus).toBe("idle");
      expect(state.status).toBe("idle");
      // But the optimistic bubble survives for the lagging consumed event —
      // reverting the native guard makes this []: the regression under test.
      expect(state.pendingUserMessages).toEqual([
        { tempId: "pend_native", content: [{ type: "input_text", text: "hi" }] },
      ]);
    });

    it("idle settles sessionStatus AND finalizes a still-streaming bubble", () => {
      useChatStore.setState({
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { responseId: "resp_live", state: "streaming", error: null },
      });

      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "idle",
      });

      const state = useChatStore.getState();
      // sessionStatus tracks the server's session-level status 1:1 — a server
      // idle means idle, and the "Working…" indicator (which reads only
      // sessionStatus) must turn off. The bubble lifecycle settles on the
      // same edge: a bare (id-less) idle is the NORMAL turn-end shape for the
      // status file and orchestration teardown, and leaving the turn
      // "streaming" hid its "Worked for" fold and Fork action until a reload.
      // Every idle that reaches here is a real turn end — control signals no
      // longer publish status.
      expect(state.sessionStatus).toBe("idle");
      expect(state.status).toBe("idle");
      expect(state.activeResponse).toEqual({
        responseId: "resp_live",
        state: "completed",
        error: null,
        completedAt: expect.any(Number),
      });
    });

    it("idle refetches the parent's child list when the conversation is a child", () => {
      // The child's cached snapshot identifies its parent; a finished turn
      // must refetch the parent's child list so the rail row's preview is
      // current (the runner can't supply a claude-native reply preview).
      client.setQueryData(["session", "conv_child1"], { parentSessionId: "conv_parent" });
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_child1",
        status: "idle",
      });
      expect(spy).toHaveBeenCalledWith({ queryKey: childSessionsQueryKey("conv_parent") });
    });

    it("idle refetches a root session's own snapshot (feeds the main-row preview)", () => {
      client.setQueryData(["session", "conv_root"], { parentSessionId: null });
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_root",
        status: "idle",
      });
      expect(spy).toHaveBeenCalledWith({ queryKey: ["session", "conv_root"] });
    });

    it("running with a NEW responseId refetches the snapshot once (turn start)", () => {
      // The runner persists turn-scoped labels (the cost advisor's
      // cost_control.plan verdict) BEFORE the harness runs; this refetch is
      // what lets the routing-verdict tooltip render mid-turn instead of
      // only after the idle/failed turn-end invalidation.
      //
      // Bind conv_ts: the once-per-turn latch compares against
      // `activeResponse.responseId`, which only advances when the status patch
      // applies — i.e. for the conversation on screen.
      useChatStore.setState({ conversationId: "conv_ts" });
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_ts",
        status: "running",
        responseId: "resp_t1",
      });
      // exact:true targets the snapshot only — the heavier
      // ["session", id, "items", ...] queries must not refetch mid-turn.
      expect(spy).toHaveBeenCalledExactlyOnceWith({
        queryKey: ["session", "conv_ts"],
        exact: true,
      });
      // Same-turn status churn (waiting park, duplicate running tick)
      // repeats the responseId — re-invalidating here would spam a
      // snapshot fetch per status event, not once per turn.
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_ts",
        status: "waiting",
        responseId: "resp_t1",
      });
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_ts",
        status: "running",
        responseId: "resp_t1",
      });
      expect(spy).toHaveBeenCalledTimes(1);
    });

    it("turn-start refetch fires per turn and leaves the turn-end refetch unchanged", () => {
      client.setQueryData(["session", "conv_cycle"], { parentSessionId: null });
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_cycle",
        status: "running",
        responseId: "resp_c1",
      });
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_cycle",
        status: "idle",
        responseId: "resp_c1",
      });
      // One full turn = exactly two snapshot refetches: the turn-start one
      // (exact) plus the pre-existing turn-end preview refresh (prefix).
      // A third call means the turn-start path double-fired; a single call
      // means one of the two boundaries regressed.
      expect(spy.mock.calls).toEqual([
        [{ queryKey: ["session", "conv_cycle"], exact: true }],
        [{ queryKey: ["session", "conv_cycle"] }],
      ]);
      // The NEXT turn carries a fresh responseId, so its start must
      // refetch again — the once-per-turn guard is per turn, not per session.
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_cycle",
        status: "running",
        responseId: "resp_c2",
      });
      expect(spy).toHaveBeenCalledTimes(3);
      expect(spy).toHaveBeenLastCalledWith({
        queryKey: ["session", "conv_cycle"],
        exact: true,
      });
    });

    it("running WITHOUT a responseId does not refetch the snapshot", () => {
      // A prior turn left an activeResponse behind: without the explicit
      // undefined guard, every id-less running tick would compare
      // undefined !== "resp_prev" and refetch on each status event.
      useChatStore.setState({
        activeResponse: { responseId: "resp_prev", state: "streaming", error: null },
      });
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_anon",
        status: "running",
      });
      // No responseId = no turn identity to dedupe on, so no refetch.
      expect(spy).not.toHaveBeenCalled();
    });

    it("patches the active session's sidebar row in lockstep — no 4 s poll lag", () => {
      // The badge reads conversation.status from the polled list; without this
      // patch it lagged the chat's live "Working…" by up to one poll (4 s).
      seedConversationsCache([conv("conv_abc", "idle"), conv("conv_other", "idle")]);
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "running" });
      const rows = readConversationRows();
      expect(rows.find((c) => c.id === "conv_abc")?.status).toBe("running");
      // Only the streamed (active) session's row moves; others wait for the poll.
      expect(rows.find((c) => c.id === "conv_other")?.status).toBe("idle");
    });

    it("patches the open session's fetched sidebar row outside the loaded pages", () => {
      client.setQueryData(["conversation-backfill", "conv_old"], conv("conv_old", "idle"));
      handleSessionEvent({ type: "session_status", conversationId: "conv_old", status: "running" });
      expect(client.getQueryData<Conversation>(["conversation-backfill", "conv_old"])?.status).toBe(
        "running",
      );
    });

    it("leaves the fetched sidebar row untouched when its status hasn't changed", () => {
      const backfillKey = ["conversation-backfill", "conv_old"];
      client.setQueryData(backfillKey, conv("conv_old", "running"));
      const backfillWrites = vi.fn();
      const unsubscribe = client.getQueryCache().subscribe((event) => {
        if (event.type === "updated" && event.query.queryKey[0] === "conversation-backfill") {
          backfillWrites();
        }
      });
      handleSessionEvent({ type: "session_status", conversationId: "conv_old", status: "running" });
      unsubscribe();
      expect(backfillWrites).not.toHaveBeenCalled();
    });

    it("collapses live 'waiting' to the list's 'running' (server-list parity)", () => {
      // GET /v1/sessions maps running/waiting → "running"; the live patch must
      // match so the badge agrees with the next poll instead of flapping.
      seedConversationsCache([conv("conv_abc", "idle")]);
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "waiting" });
      expect(readConversationRows().find((c) => c.id === "conv_abc")?.status).toBe("running");
    });

    it("maps 'failed'→'failed' and 'idle'→'idle' in the sidebar row", () => {
      seedConversationsCache([conv("conv_abc", "running")]);
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "failed" });
      expect(readConversationRows().find((c) => c.id === "conv_abc")?.status).toBe("failed");
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      expect(readConversationRows().find((c) => c.id === "conv_abc")?.status).toBe("idle");
    });

    it("drops the sidebar row to 'idle' while background shells outlive the turn", () => {
      // The claude-native turn settles to idle while shells keep running. The
      // session takes a new message right away, so the row must NOT keep
      // spinning — only the in-chat indicator reports the shells (via the
      // tally, which stays put for it).
      seedConversationsCache([conv("conv_abc", "running")]);
      useChatStore.setState({ conversationId: "conv_abc", backgroundTaskCount: 1 });
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      expect(readConversationRows().find((c) => c.id === "conv_abc")?.status).toBe("idle");
      expect(useChatStore.getState().backgroundTaskCount).toBe(1);
    });

    it("drops the sidebar row to 'idle' once the last background shell finishes", () => {
      // The finishing Stop hook carries an authoritative `background_task_count: 0`,
      // which clears the tally — the sidebar spinner must then go out.
      seedConversationsCache([conv("conv_abc", "running")]);
      useChatStore.setState({ conversationId: "conv_abc", backgroundTaskCount: 1 });
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "idle",
        backgroundTaskCount: 0,
      });
      expect(readConversationRows().find((c) => c.id === "conv_abc")?.status).toBe("idle");
    });
  });

  describe("session.agent_changed", () => {
    /**
     * Re-route GET /v1/sessions/conv_sw to a post-switch snapshot: bound
     * to the cloned agent and carrying the claude-native wrapper label
     * (the switch route recomputes presentation labels for the target
     * harness). Everything else falls through to the default handler.
     */
    function serveNativeSnapshot(): void {
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.split("?")[0] === "/v1/sessions/conv_sw" && (init?.method ?? "GET") === "GET") {
          return mockResponse({
            id: "conv_sw",
            agent_id: "ag_clone",
            agent_name: "Claude Code (switch ag_clone)",
            status: "idle",
            created_at: 0,
            items: [],
            labels: { "omnigent.wrapper": "claude-code-native-ui" },
          });
        }
        return defaultFetchHandler(input, init);
      });
    }

    it("sdk→native switch: refreshed binding stops idle from clearing the optimistic bubble (first-message regression)", async () => {
      // The reported bug: a session bound while on an SDK agent (debby,
      // isNativeTerminalSession=false) is switched in place to a native
      // agent (Claude Code). The store never re-binds (same URL), so
      // without the agent_changed refresh the stale false flag lets the
      // session.status idle handler wipe the first message's optimistic
      // bubble — it only reappears when the slow transcript round-trip
      // finally emits session.input.consumed.
      seedSession("conv_sw", []);
      await useChatStore.getState().switchTo("conv_sw");
      // Pre-switch: default snapshot has no wrapper label → SDK lifecycle.
      expect(useChatStore.getState().isNativeTerminalSession).toBe(false);

      serveNativeSnapshot();
      handleSessionEvent({
        type: "session_agent_changed",
        conversationId: "conv_sw",
        agentId: "ag_clone",
        agentName: "Claude Code (switch ag_clone)",
      });
      // The handler kicks an async snapshot refetch; the flag flipping to
      // true proves the fresh (native-labelled) snapshot was applied.
      await vi.waitFor(() => {
        expect(useChatStore.getState().isNativeTerminalSession).toBe(true);
      });

      // First message after the switch: optimistic bubble + idle churn
      // from the native cold start. With the refreshed flag the native
      // guard holds the bubble for the lagging consumed event; before the
      // fix this was [] — the disappeared-first-message bug.
      useChatStore.setState({
        status: "streaming",
        activeResponse: null,
        pendingUserMessages: [
          { tempId: "pend_first", content: [{ type: "input_text", text: "hi new agent" }] },
        ],
      });
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_sw",
        status: "idle",
      });
      expect(useChatStore.getState().pendingUserMessages).toEqual([
        { tempId: "pend_first", content: [{ type: "input_text", text: "hi new agent" }] },
      ]);
    });

    it("applies the event's binding immediately and leaves transcript state untouched", async () => {
      const items: ConversationItem[] = [
        userMessage("resp_1", "before switch"),
        assistantMessage("resp_1", "answer"),
      ];
      seedSession("conv_sw", items);
      await useChatStore.getState().switchTo("conv_sw");
      const blocksBefore = useChatStore.getState().blocks;
      expect(blocksBefore.length).toBe(2);
      const pending = [
        { tempId: "pend_keep", content: [{ type: "input_text" as const, text: "queued" }] },
      ];
      useChatStore.setState({ pendingUserMessages: pending });
      const spy = vi.spyOn(client, "invalidateQueries");

      serveNativeSnapshot();
      handleSessionEvent({
        type: "session_agent_changed",
        conversationId: "conv_sw",
        agentId: "ag_clone",
        agentName: "Claude Code (switch ag_clone)",
      });

      // Synchronous patch from the event itself — no fetch needed for the
      // header to show the new agent.
      expect(useChatStore.getState().boundAgentId).toBe("ag_clone");
      expect(useChatStore.getState().boundAgentName).toBe("Claude Code (switch ag_clone)");
      // Observers (other tabs/users) learn about the switch only via this
      // event — the header card and sidebar row must refetch.
      expect(spy).toHaveBeenCalledWith({ queryKey: ["session-agent", "conv_sw"] });
      expect(spy).toHaveBeenCalledWith({ queryKey: ["conversations"] });

      await vi.waitFor(() => {
        expect(useChatStore.getState().isNativeTerminalSession).toBe(true);
      });
      const state = useChatStore.getState();
      expect(spy).toHaveBeenCalledWith({ queryKey: ["skills", "conv_sw"] });
      // An in-place switch keeps the SAME session/transcript: the refresh
      // must not rebuild or clear blocks (same array reference — nothing
      // was touched) nor drop un-acked optimistic bubbles.
      expect(state.blocks).toBe(blocksBefore);
      expect(state.pendingUserMessages).toEqual(pending);
    });

    it("resets the switched session's terminal cache and refetches it", async () => {
      seedSession("conv_sw", []);
      await useChatStore.getState().switchTo("conv_sw");
      // Stale entry: the old agent's terminal. The switch's runner-side
      // reset closes it, but the cache is SSE-primary with union-on-fetch
      // semantics, so a missed `session.resource.deleted` would pin it
      // forever — the dead "tui · Closed" tab whose attach fails.
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_sw"), [
        { id: "terminal_tui_main", name: "tui", session: "main", running: true },
      ]);
      const spy = vi.spyOn(client, "invalidateQueries");

      serveNativeSnapshot();
      handleSessionEvent({
        type: "session_agent_changed",
        conversationId: "conv_sw",
        agentId: "ag_clone",
        agentName: "Claude Code (switch ag_clone)",
      });

      // The stale terminal is dropped synchronously…
      expect(client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_sw"))).toEqual([]);
      // …and the authoritative list is refetched (the new agent's
      // terminal still lands via its own `created` event regardless).
      expect(spy).toHaveBeenCalledWith({ queryKey: terminalsQueryKey("conv_sw") });
      await tick();
    });

    it("ignores the event when it targets a different conversation", async () => {
      seedSession("conv_active", []);
      seedSession("conv_other", []);
      await useChatStore.getState().switchTo("conv_active");
      const boundBefore = useChatStore.getState().boundAgentId;

      handleSessionEvent({
        type: "session_agent_changed",
        conversationId: "conv_other",
        agentId: "ag_foreign",
        agentName: "Other Agent",
      });
      await tick();

      // A stray event for another session (e.g. a stale pump draining
      // after navigation) must not relabel the active session's binding.
      expect(useChatStore.getState().boundAgentId).toBe(boundBefore);
      expect(useChatStore.getState().boundAgentName).not.toBe("Other Agent");
      expect(useChatStore.getState().isNativeTerminalSession).toBe(false);
    });

    it("marks workspace-environment stale without refetching (os_env boundary recovery)", async () => {
      seedSession("conv_sw", []);
      await useChatStore.getState().switchTo("conv_sw");
      const spy = vi.spyOn(client, "invalidateQueries");

      handleSessionEvent({
        type: "session_agent_changed",
        conversationId: "conv_sw",
        agentId: "ag_clone",
        agentName: "Claude Code (switch ag_clone)",
      });

      // The new agent may have a different (or no) os_env, changing
      // Files-tab availability — but the server's runner reset hasn't run
      // yet when this event fires, so the handler must mark the env query
      // stale WITHOUT an immediate refetch (refetchType "none"): a refetch
      // now would re-serve the OLD agent's still-cached env. The prompt
      // refetch arrives via session.changed_files.invalidated after the
      // reset; this stale-mark is the recovery path for a lost reset.
      expect(spy).toHaveBeenCalledWith({
        queryKey: ["workspace-environment", "conv_sw"],
        refetchType: "none",
      });
      spy.mockRestore();
    });
  });

  describe("session.terminal_pending", () => {
    it("sets terminalPending=true while the runner spins up the terminal", () => {
      useChatStore.setState({ terminalPending: false });
      const event: SessionTerminalPendingEvent = {
        type: "session_terminal_pending",
        conversationId: "conv_abc",
        pending: true,
      };
      handleSessionEvent(event);
      expect(useChatStore.getState().terminalPending).toBe(true);
    });

    it("clears terminalPending=false once the terminal lands or auto-create fails", () => {
      // The runner emits pending=false in a finally, so both the
      // success and the failure path drop the spinner.
      useChatStore.setState({ terminalPending: true });
      handleSessionEvent({
        type: "session_terminal_pending",
        conversationId: "conv_abc",
        pending: false,
      });
      expect(useChatStore.getState().terminalPending).toBe(false);
    });
  });

  describe("session.sandbox_status", () => {
    it("turns the sent first message into an undelivered one when the launch fails", async () => {
      // A launch reports "failed" early and again once the server has marked its
      // saved inputs failed; the earlier read answering last must not win. Neither
      // read may undo the live "failed" stage a replica without the launch lacks.
      const lost = { type: "input_text" as const, text: "Summarize the open PRs" };
      const snapshot = (startup: string, failedInputs: unknown[]) =>
        mockResponse({
          id: "conv_abc",
          agent_id: "agent_xyz",
          status: "failed",
          created_at: 0,
          items: [],
          labels: { "omnigent.startup": startup },
          sandbox_status: { stage: "provisioning" },
          pending_elicitations: [],
          pending_inputs: [],
          failed_inputs: failedInputs,
        });
      let answerEarlyRead!: (response: Response) => void;
      fetchMock
        .mockImplementationOnce(
          () =>
            new Promise<Response>((resolve) => {
              answerEarlyRead = resolve;
            }),
        )
        .mockResolvedValueOnce(
          snapshot("failed", [{ pending_id: "pending_first", content: [lost] }]),
        );
      useChatStore.setState({
        startupPending: true,
        pendingUserMessages: [{ tempId: "tmp_first", content: [lost], posted: true }],
      });

      for (let report = 0; report < 2; report += 1) {
        handleSessionEvent({
          type: "session_sandbox_status",
          conversationId: "conv_abc",
          stage: "failed",
          error: "managed host did not come online",
        });
      }
      await vi.waitFor(() => expect(useChatStore.getState().failedInputs).toHaveLength(1));
      answerEarlyRead(snapshot("pending", []));
      await tick();
      await tick();

      expect(useChatStore.getState()).toMatchObject({
        failedInputs: [{ pendingId: "pending_first", content: [lost] }],
        pendingUserMessages: [],
        startupPending: false,
        sandboxStatus: { stage: "failed", error: "managed host did not come online" },
      });
    });

    describe("failed-launch re-reads", () => {
      const lost = { type: "input_text" as const, text: "Summarize the open PRs" };
      const failedEntry = { pending_id: "pending_first", content: [lost] };
      const snapshot = (startup: string, queued: unknown[], failed: unknown[]) =>
        mockResponse({
          id: "conv_abc",
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.startup": startup },
          pending_elicitations: [],
          pending_inputs: queued,
          failed_inputs: failed,
        });
      const deferred = () => {
        let answer!: (response: Response) => void;
        const response = new Promise<Response>((resolve) => {
          answer = resolve;
        });
        return { response, answer };
      };
      const failLaunch = () =>
        handleSessionEvent({
          type: "session_sandbox_status",
          conversationId: "conv_abc",
          stage: "failed",
          error: "managed host did not come online",
        });

      it.each([
        ["before", true],
        ["after", false],
      ])("drops an older failure read that lands %s the newest one", async (_order, staleFirst) => {
        // Three reports start reads in turn; the second lands, then the stale
        // first (read before the inputs failed) and the third, in either order.
        const first = deferred();
        const third = deferred();
        fetchMock
          .mockImplementationOnce(() => first.response)
          .mockResolvedValueOnce(snapshot("failed", [], [failedEntry]))
          .mockImplementationOnce(() => third.response);
        useChatStore.setState({ failedInputs: [], pendingUserMessages: [] });

        failLaunch();
        failLaunch();
        await vi.waitFor(() => expect(useChatStore.getState().failedInputs).toHaveLength(1));
        failLaunch();
        await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
        const stale = () => first.answer(snapshot("pending", [failedEntry], []));
        const newest = () => third.answer(snapshot("failed", [], [failedEntry]));
        if (staleFirst) stale();
        newest();
        if (!staleFirst) {
          await tick();
          stale();
        }
        await tick();
        await tick();

        expect(useChatStore.getState().failedInputs).toEqual([
          { pendingId: "pending_first", content: [lost] },
        ]);
      });

      const deliver = (clearedPendingId: string | null) =>
        handleSessionEvent({
          type: "session_input_consumed",
          itemId: "item_first",
          itemType: "message",
          data: { role: "user", content: [lost] },
          clearedPendingId,
        });

      it.each([
        ["already showing", true],
        ["not yet shown", false],
      ])(
        "keeps a message another client delivered from coming back (failure %s)",
        async (_case, shown) => {
          const beforeDelivery = deferred();
          const afterDelivery = deferred();
          fetchMock
            .mockImplementationOnce(() => beforeDelivery.response)
            .mockImplementationOnce(() => afterDelivery.response);
          useChatStore.setState({
            failedInputs: shown ? [{ pendingId: "pending_first", content: [lost] }] : [],
            pendingUserMessages: [],
          });

          // A failure read is out when the delivery's receipt arrives.
          failLaunch();
          await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
          deliver("pending_first");
          expect(useChatStore.getState().failedInputs).toEqual([]);
          await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
          beforeDelivery.answer(snapshot("failed", [], [failedEntry]));
          await tick();
          expect(useChatStore.getState().failedInputs).toEqual([]);
          afterDelivery.answer(snapshot("ready", [], []));
          await tick();
          await tick();

          expect(useChatStore.getState().failedInputs).toEqual([]);
        },
      );

      it("clears a delivered message whose receipt doesn't name it", async () => {
        // A non-native delivery's receipt carries no pending id.
        fetchMock.mockResolvedValueOnce(snapshot("ready", [], []));
        useChatStore.setState({
          failedInputs: [{ pendingId: "pending_first", content: [lost] }],
          pendingUserMessages: [],
        });

        deliver(null);

        await vi.waitFor(() => expect(useChatStore.getState().failedInputs).toEqual([]));
      });
    });

    it("learns the provisioned host without a browser message POST", async () => {
      fetchMock.mockResolvedValueOnce(
        mockResponse({
          id: "conv_abc",
          agent_id: "agent_xyz",
          host_id: "host_managed",
          status: "idle",
          created_at: 0,
          items: [],
          labels: {},
          pending_elicitations: [],
          pending_inputs: [],
        }),
      );
      handleSessionEvent({
        type: "session_sandbox_status",
        conversationId: "conv_abc",
        stage: "connecting",
        error: null,
      });
      await tick();
      expect(getSessionHost("conv_abc")).toBe("host_managed");
      expect(useChatStore.getState().sessionHostId).toBe("host_managed");
      expect(fetchMock.mock.calls.every(([, init]) => init?.method !== "POST")).toBe(true);
    });

    it.each(["connecting", "ready"] as const)(
      "refreshes cached fallback shells when the sandbox is %s",
      async (stage) => {
        const queryKey = ["session-agent", "conv_abc"];
        const otherKey = ["session-agent", "other-session"];
        client.setQueryData(queryKey, { terminals: ["bash"] });
        client.setQueryData(otherKey, { terminals: ["bash"] });
        const fetchAgent = vi.fn().mockResolvedValue({ terminals: ["zsh", "bash"] });
        const options = { queryKey, staleTime: Infinity, queryFn: fetchAgent };
        expect(await client.fetchQuery(options)).toEqual({ terminals: ["bash"] });
        expect(fetchAgent).not.toHaveBeenCalled();

        handleSessionEvent({
          type: "session_sandbox_status",
          conversationId: "conv_abc",
          stage,
          error: null,
        });

        expect(await client.fetchQuery(options)).toEqual({ terminals: ["zsh", "bash"] });
        expect(fetchAgent).toHaveBeenCalledTimes(1);
        expect(client.getQueryState(otherKey)?.isInvalidated).toBe(false);
      },
    );

    it("discards an initial fallback request that completes after readiness", async () => {
      const queryKey = ["session-agent", "conv_abc"];
      let resolveInitial!: (agent: { terminals: string[] }) => void;
      const initialRequest = new Promise<{ terminals: string[] }>((resolve) => {
        resolveInitial = resolve;
      });
      const fetchAgent = vi
        .fn()
        .mockReturnValueOnce(initialRequest)
        .mockResolvedValue({ terminals: ["zsh", "bash"] });
      const observer = new QueryObserver(client, {
        queryKey,
        queryFn: fetchAgent,
        staleTime: Infinity,
      });
      const unsubscribe = observer.subscribe(() => {});
      onTestFinished(unsubscribe);
      expect(fetchAgent).toHaveBeenCalledTimes(1);

      for (const stage of ["connecting", "ready"] as const) {
        handleSessionEvent({
          type: "session_sandbox_status",
          conversationId: "conv_abc",
          stage,
          error: null,
        });
      }
      resolveInitial({ terminals: ["bash"] });
      await vi.waitFor(() => {
        expect(client.getQueryData(queryKey)).toEqual({ terminals: ["zsh", "bash"] });
      });
    });

    it.each([
      ["failed", false],
      ["is still waiting", true],
    ])(
      "rereads the Files panel once the sandbox is ready, after a read that %s",
      async (_case, pending) => {
        // A still-waiting read is answered, with stale data, only after the reread lands.
        const lateAnswers: (() => void)[] = [];
        const readBeforeLaunch = () =>
          pending
            ? new Promise((resolve) => {
                lateAnswers.push(() => resolve({ available: false }));
              })
            : Promise.reject(new Error("409 "));
        const observe = (queryKey: string[]) => {
          const read = vi
            .fn()
            .mockImplementationOnce(readBeforeLaunch)
            .mockResolvedValue({ available: true });
          const observer = new QueryObserver(client, {
            queryKey,
            queryFn: read,
            staleTime: 60_000,
          });
          onTestFinished(observer.subscribe(() => {}));
          return read;
        };
        const keys = [
          ["workspace-environment", "conv_abc"],
          ["workspace-changed-files", "conv_abc"],
          ["workspace-all-files", "conv_abc", ""],
        ];
        const reads = keys.map(observe);
        const otherSessionRead = observe(["workspace-environment", "other-session"]);
        await tick();

        handleSessionEvent({
          type: "session_sandbox_status",
          conversationId: "conv_abc",
          stage: "ready",
          error: null,
        });

        await vi.waitFor(() => {
          for (const queryKey of keys) {
            expect(client.getQueryData(queryKey)).toEqual({ available: true });
          }
        });
        expect(lateAnswers).toHaveLength(pending ? keys.length + 1 : 0);
        for (const answer of lateAnswers) answer();
        await tick();
        for (const queryKey of keys) {
          expect(client.getQueryData(queryKey)).toEqual({ available: true });
        }
        for (const read of reads) expect(read).toHaveBeenCalledTimes(2);
        expect(otherSessionRead).toHaveBeenCalledTimes(1);
      },
    );

    it.each([
      ["clears it when the launch moved on", "provisioning", null],
      ["keeps it while the launch still asks", "action_required", "Sign in."],
    ] as const)(
      "a reloaded snapshot of a dismissed warning %s",
      async (_label, stage, dismissed) => {
        useChatStore.setState({
          conversationId: "conv_abc",
          sandboxStatus: { stage: "action_required", error: null, details: "Sign in." },
          sandboxActionDismissed: "Sign in.",
        });
        fetchMock.mockImplementation(() =>
          mockResponse({
            id: "conv_abc",
            agent_id: "agent_xyz",
            status: "idle",
            created_at: 0,
            items: [],
            labels: {},
            sandbox_status: {
              stage,
              error: null,
              details: stage === "action_required" ? "Sign in." : null,
            },
          }),
        );
        await useChatStore.getState().refreshSessionState("conv_abc");
        expect(useChatStore.getState().sandboxStatus?.stage).toBe(stage);
        expect(useChatStore.getState().sandboxActionDismissed).toBe(dismissed);
      },
    );

    it("advances the provisioning indicator through launch stages", () => {
      useChatStore.setState({
        sandboxStatus: { stage: "provisioning", error: null },
        runnerLaunchedAt: null,
      });
      handleSessionEvent({
        type: "session_sandbox_status",
        conversationId: "conv_abc",
        stage: "cloning",
        error: null,
        provider: "example-provider",
      });
      expect(useChatStore.getState().sandboxStatus).toEqual({
        stage: "cloning",
        error: null,
        provider: "example-provider",
      });
      expect(useChatStore.getState().runnerLaunchedAt).toBeNull();
    });

    it("clears the indicator on ready and starts the launch grace", () => {
      // `ready` means the session now looks like any host-bound
      // session — retaining the status would strand the banner on. Its
      // runner is up but has not created its terminal yet.
      useChatStore.setState({
        sandboxStatus: { stage: "connecting", error: null },
        runnerLaunchedAt: null,
      });
      const before = Date.now();
      handleSessionEvent({
        type: "session_sandbox_status",
        conversationId: "conv_abc",
        stage: "ready",
        error: null,
      });
      expect(useChatStore.getState().sandboxStatus).toBeNull();
      expect(useChatStore.getState().runnerLaunchedAt).toBeGreaterThanOrEqual(before);
    });

    it("retains the failure reason on failed", () => {
      // The failed status stays so the session page can explain why
      // the sandbox never came up (mirrors the server's cache, which
      // retains failures across reloads).
      useChatStore.setState({ sandboxStatus: { stage: "starting", error: null } });
      handleSessionEvent({
        type: "session_sandbox_status",
        conversationId: "conv_abc",
        stage: "failed",
        error: "managed sandbox launch failed: boom",
      });
      expect(useChatStore.getState().sandboxStatus).toEqual({
        stage: "failed",
        error: "managed sandbox launch failed: boom",
      });
    });

    it.each([
      ["provisioning", false],
      ["connecting", true],
      ["ready", true],
    ] as const)("refetches the host binding on %s: %s", (stage, refetches) => {
      // The server binds the sandbox host before announcing `connecting`.
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_sandbox_status",
        conversationId: "conv_abc",
        stage,
        error: null,
      });
      const sessionRefetch = { queryKey: ["session", "conv_abc"], exact: true };
      const hostsRefetch = { queryKey: ["hosts"] };
      if (refetches) {
        expect(spy).toHaveBeenCalledWith(sessionRefetch);
        expect(spy).toHaveBeenCalledWith(hostsRefetch);
      } else {
        expect(spy).not.toHaveBeenCalled();
      }
      spy.mockRestore();
    });
  });

  describe("session.mcp_startup", () => {
    const starting: Record<string, McpServerStartup> = {
      safe: { status: "starting", error: null },
    };

    async function bindStartingSession(history: ConversationItem[] = []): Promise<void> {
      await useChatStore.getState().switchTo(null);
      seedSession("conv_abc", history);
      sessionMcpStartup.set("conv_abc", starting);
      sessionLabels.set("conv_abc", { "omnigent.wrapper": "codex-native-ui" });
      await useChatStore.getState().switchTo("conv_abc");
    }

    async function streamFrames(...frames: string[]): Promise<void> {
      const sink = pushableStream();
      const pump = pumpStreamEvents(
        "conv_abc",
        sink.stream,
        new AbortController(),
        useChatStore.setState,
        useChatStore.getState,
      );
      frames.forEach(sink.push);
      sink.push("data: [DONE]\n\n");
      sink.close();
      await pump;
    }

    describe.each(["new", "resumed"])("%s session", (kind) => {
      it.each([
        ["native text delta", sse("response.output_text.delta", { message_id: "m1", delta: "H" })],
        [
          "response text delta",
          sse("response.output_text.delta", { delta: "Hello from the active assistant turn. " }),
        ],
        [
          "live committed text",
          sse("response.output_item.done", {
            item: assistantMessage("resp_current", "New assistant text"),
          }),
        ],
      ])(
        "dismisses MCP startup on the first %s without waiting for MCP readiness",
        async (_label, frame) => {
          const history =
            kind === "resumed"
              ? [
                  userMessage("resp_old", "Old question"),
                  assistantMessage("resp_old", "Old answer"),
                ]
              : [];
          await bindStartingSession(history);
          expect(useChatStore.getState().mcpStartup).toEqual(starting);

          handleSessionEvent({
            type: "session_status",
            conversationId: "conv_abc",
            status: "running",
            responseId: "resp_current",
          });
          expect(useChatStore.getState().mcpStartup).toEqual(starting);

          const sink = pushableStream();
          const pump = pumpStreamEvents(
            "conv_abc",
            sink.stream,
            new AbortController(),
            useChatStore.setState,
            useChatStore.getState,
          );
          try {
            sink.push(frame);
            await tick();
            expect(useChatStore.getState().mcpStartup).toBeNull();
            expect(useChatStore.getState().sessionStatus).toBe("running");
            expect(useChatStore.getState().activeResponse?.state).toBe("streaming");
          } finally {
            sink.push("data: [DONE]\n\n");
            sink.close();
            await pump;
          }
        },
      );
    });

    it("keeps startup dismissed through late progress and metadata snapshots, then re-arms on a new launch", async () => {
      await bindStartingSession();

      await streamFrames(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: starting,
      });
      expect(useChatStore.getState().mcpStartup).toBeNull();

      handleSessionEvent({
        type: "session_agent_changed",
        conversationId: "conv_abc",
        agentId: "agent_xyz",
        agentName: "Test agent",
      });
      await tick();
      expect(useChatStore.getState().mcpStartup).toBeNull();

      handleSessionEvent({
        type: "session_terminal_pending",
        conversationId: "conv_abc",
        pending: true,
      });
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: starting,
      });
      expect(useChatStore.getState().mcpStartup).toEqual(starting);

      await streamFrames(sse("response.output_text.delta", { message_id: "m2", delta: "Resumed" }));
      handleSessionEvent({
        type: "session_terminal_pending",
        conversationId: "conv_abc",
        pending: true,
      });
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: starting,
      });
      expect(useChatStore.getState().mcpStartup).toBeNull();
    });

    it("does not dismiss startup for empty deltas or restored assistant history", async () => {
      await bindStartingSession([assistantMessage("resp_old", "Historical answer")]);
      expect(useChatStore.getState().mcpStartup).toEqual(starting);

      await streamFrames(
        sse("response.output_text.delta", { message_id: "m1", delta: "", final: true }),
        sse("response.output_item.done", {
          item: assistantMessage("resp_old", "Historical answer"),
        }),
      );
      expect(useChatStore.getState().mcpStartup).toEqual(starting);
    });

    it("ignores startup progress that first arrives after live text", async () => {
      await bindStartingSession();
      handleSessionEvent({ type: "session_mcp_startup", conversationId: "conv_abc", servers: {} });
      await streamFrames(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: starting,
      });
      expect(useChatStore.getState().mcpStartup).toBeNull();
    });

    it.each([false, true])(
      "does not resurrect startup when the initial snapshot resolves after live text (pending=%s)",
      async (pending) => {
        await useChatStore.getState().switchTo(null);
        seedSession("conv_abc", [assistantMessage("resp_old", "Historical answer")]);
        sessionMcpStartup.set("conv_abc", starting);
        sessionTerminalPending.set("conv_abc", pending);
        let resolveSnapshot!: (response: Response) => void;
        const snapshot = new Promise<Response>((resolve) => {
          resolveSnapshot = resolve;
        });
        fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).split("?")[0] === "/v1/sessions/conv_abc") return snapshot;
          return defaultFetchHandler(input, init);
        });
        const binding = useChatStore.getState().switchTo("conv_abc");
        await tick();
        expect(useChatStore.getState().loadingConversation).toBe(true);

        await streamFrames(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
        resolveSnapshot(defaultFetchHandler("/v1/sessions/conv_abc"));
        await binding;
        expect(useChatStore.getState().loadingConversation).toBe(false);
        expect(useChatStore.getState().mcpStartup).toBeNull();
      },
    );

    it.each(["binding refresh", "warm reconnect"])(
      "rearms a new launch first observed by a %s snapshot",
      async (source) => {
        await bindStartingSession();
        await streamFrames(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
        expect(useChatStore.getState().mcpStartup).toBeNull();
        sessionTerminalPending.set("conv_abc", true);

        if (source === "binding refresh") {
          handleSessionEvent({
            type: "session_agent_changed",
            conversationId: "conv_abc",
            agentId: "agent_xyz",
            agentName: "Test agent",
          });
        } else {
          seedSession("conv_other");
          await useChatStore.getState().switchTo("conv_other");
          await useChatStore.getState().switchTo("conv_abc");
        }
        await tick();
        expect(useChatStore.getState().mcpStartup).toEqual(starting);

        await streamFrames(
          sse("response.output_text.delta", { message_id: "m2", delta: "Resumed" }),
        );
        handleSessionEvent({
          type: "session_terminal_pending",
          conversationId: "conv_abc",
          pending: true,
        });
        handleSessionEvent({
          type: "session_mcp_startup",
          conversationId: "conv_abc",
          servers: starting,
        });
        expect(useChatStore.getState().mcpStartup).toBeNull();
      },
    );

    it.each([false, true])(
      "ignores a stale pending snapshot after more live text (joined refresh=%s)",
      async (joinedRefresh) => {
        await bindStartingSession();
        await streamFrames(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
        sessionTerminalPending.set("conv_abc", true);
        const staleSnapshot = defaultFetchHandler("/v1/sessions/conv_abc");
        let resolveSnapshot!: (response: Response) => void;
        const snapshot = new Promise<Response>((resolve) => {
          resolveSnapshot = resolve;
        });
        fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).split("?")[0] === "/v1/sessions/conv_abc") return snapshot;
          return defaultFetchHandler(input, init);
        });
        const refresh = () =>
          handleSessionEvent({
            type: "session_agent_changed",
            conversationId: "conv_abc",
            agentId: "agent_xyz",
            agentName: "Test agent",
          });
        refresh();
        await tick();
        await streamFrames(
          sse("response.output_text.delta", { message_id: "m2", delta: "More text" }),
        );
        if (joinedRefresh) refresh();
        resolveSnapshot(staleSnapshot);
        await tick();
        handleSessionEvent({
          type: "session_mcp_startup",
          conversationId: "conv_abc",
          servers: starting,
        });
        expect(useChatStore.getState().mcpStartup).toBeNull();
      },
    );

    it("dismisses only the conversation whose background stream produced text", async () => {
      const sink = pushableStream();
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === "/v1/sessions/conv_abc/stream") {
          return mockResponse(null, { bodyStream: sink.stream });
        }
        return defaultFetchHandler(input, init);
      });
      await bindStartingSession();
      seedSession("conv_other");
      sessionMcpStartup.set("conv_other", starting);
      await useChatStore.getState().switchTo("conv_other");
      try {
        sink.push(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
        await tick();
        expect(conversationRegistry.peek("conv_abc")?.getState().mcpStartup).toBeNull();
        expect(useChatStore.getState().mcpStartup).toEqual(starting);
        await useChatStore.getState().switchTo("conv_abc");
        expect(useChatStore.getState().mcpStartup).toBeNull();
      } finally {
        sink.push("data: [DONE]\n\n");
        sink.close();
        await tick();
      }
    });

    it("mirrors an in-flight startup map for the MCP startup band", () => {
      useChatStore.setState({ mcpStartup: null });
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: {
          safe: { status: "ready", error: null },
          "storage-console": { status: "starting", error: null },
        },
      });
      expect(useChatStore.getState().mcpStartup).toEqual({
        safe: { status: "ready", error: null },
        "storage-console": { status: "starting", error: null },
      });
    });

    it("clears the map once every server settles ready", () => {
      // An all-ready map means startup completed cleanly — retaining it
      // would strand the startup band on screen.
      useChatStore.setState({
        mcpStartup: { safe: { status: "starting", error: null } },
      });
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: { safe: { status: "ready", error: null } },
      });
      expect(useChatStore.getState().mcpStartup).toBeNull();
    });

    it("drops a settled map with failures and cancellations — diagnostics stay out of the chat", () => {
      // A settled round must clear the band even when servers never came
      // up: startup failures are setup diagnostics for host logs, and
      // retaining them rendered an inline notice in the chat viewport.
      useChatStore.setState({
        mcpStartup: { safe: { status: "starting", error: null } },
      });
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: {
          safe: { status: "failed", error: "handshake failed" },
          "storage-console": { status: "cancelled", error: null },
        },
      });
      expect(useChatStore.getState().mcpStartup).toBeNull();
    });

    it("keeps an in-flight map that already carries a failure — the spinner names the rest", () => {
      // While any server is still starting the round is live: the map is
      // retained so the band keeps naming the still-pending servers.
      useChatStore.setState({ mcpStartup: null });
      handleSessionEvent({
        type: "session_mcp_startup",
        conversationId: "conv_abc",
        servers: {
          safe: { status: "failed", error: "handshake failed" },
          "storage-console": { status: "starting", error: null },
        },
      });
      expect(useChatStore.getState().mcpStartup).toEqual({
        safe: { status: "failed", error: "handshake failed" },
        "storage-console": { status: "starting", error: null },
      });
    });

    it("drops a settled-with-failures map arriving via the session snapshot", async () => {
      // A client reloading after a failed startup round reads the map
      // from the snapshot, not the live stream. The snapshot intake must
      // apply the same live-round-only rule, or a reload resurrects the
      // inline failure notice the live handler drops.
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (
          url.split("?")[0] === "/v1/sessions/conv_mcp_snapshot" &&
          (init?.method ?? "GET") === "GET"
        ) {
          return mockResponse({
            id: "conv_mcp_snapshot",
            agent_id: "agent_xyz",
            status: "idle",
            created_at: 0,
            items: [],
            mcp_startup: {
              safe: { status: "failed", error: "handshake failed" },
            },
          });
        }
        return defaultFetchHandler(input, init);
      });

      await useChatStore.getState().switchTo("conv_mcp_snapshot");

      expect(useChatStore.getState().mcpStartup).toBeNull();
    });

    it("seeds an in-flight map arriving via the session snapshot", async () => {
      // The mid-boot reload is the case the band's snapshot seeding
      // exists for — the live-round-only rule must not drop it.
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (
          url.split("?")[0] === "/v1/sessions/conv_mcp_booting" &&
          (init?.method ?? "GET") === "GET"
        ) {
          return mockResponse({
            id: "conv_mcp_booting",
            agent_id: "agent_xyz",
            status: "idle",
            created_at: 0,
            items: [],
            mcp_startup: {
              safe: { status: "starting", error: null },
            },
          });
        }
        return defaultFetchHandler(input, init);
      });

      await useChatStore.getState().switchTo("conv_mcp_booting");

      expect(useChatStore.getState().mcpStartup).toEqual({
        safe: { status: "starting", error: null },
      });
    });
  });

  describe("refreshSessionState", () => {
    it("retains an optimistic model through a snapshot without a native report", async () => {
      useChatStore.setState({
        conversationId: "conv_model_seed",
        sessionModelSeeded: true,
        sessionModelOverride: "system.ai.claude-opus-4-8[1m]",
        llmModel: "system.ai.claude-opus-4-8[1m]",
      });
      fetchMock.mockImplementation(() =>
        mockResponse({
          id: "conv_model_seed",
          agent_id: "agent_xyz",
          agent_name: "Claude Code",
          status: "idle",
          created_at: 0,
          items: [],
          harness: "claude",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          llm_model: null,
        }),
      );
      await useChatStore.getState().refreshSessionState("conv_model_seed");
      expect(useChatStore.getState()).toMatchObject({
        sessionModelSeeded: true,
        sessionModelOverride: "system.ai.claude-opus-4-8[1m]",
        llmModel: "system.ai.claude-opus-4-8[1m]",
      });
      handleSessionEvent({
        type: "session_model",
        conversationId: "conv_model_seed",
        model: "claude-sonnet-5",
      });
      expect(useChatStore.getState()).toMatchObject({
        sessionModelSeeded: false,
        llmModel: "claude-sonnet-5",
      });
    });

    it("forces a fresh snapshot and applies runner-backed Codex model options", async () => {
      useChatStore.setState({
        conversationId: "conv_codex",
        codexModelOptions: [],
        terminalPending: false,
      });
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.split("?")[0] === "/v1/sessions/conv_codex" && (init?.method ?? "GET") === "GET") {
          return mockResponse({
            id: "conv_codex",
            agent_id: "agent_xyz",
            agent_name: "Codex Agent",
            status: "idle",
            created_at: 0,
            items: [],
            labels: { "omnigent.wrapper": "codex-native-ui" },
            llm_model: "gpt-5.5",
            harness: "codex",
            model_options: [
              {
                id: "gpt-5.5",
                model: "gpt-5.5",
                displayName: "GPT-5.5",
                defaultReasoningEffort: "medium",
                supportedReasoningEfforts: [
                  { reasoningEffort: "low", description: "Low" },
                  { reasoningEffort: "medium", description: "Medium" },
                  { reasoningEffort: "xhigh", description: "Extra high" },
                ],
                isDefault: true,
              },
            ],
            terminal_pending: true,
          });
        }
        return defaultFetchHandler(input, init);
      });

      await useChatStore.getState().refreshSessionState("conv_codex");

      const sessionFetch = fetchMock.mock.calls.find(([u]) =>
        String(u).startsWith("/v1/sessions/conv_codex?"),
      );
      expect(String(sessionFetch?.[0])).toContain("refresh_state=true");
      expect(useChatStore.getState()).toMatchObject({
        boundAgentName: "Codex Agent",
        isNativeTerminalSession: true,
        llmModel: "gpt-5.5",
        sessionHarness: "codex",
        terminalPending: true,
        codexModelOptions: [
          {
            id: "gpt-5.5",
            model: "gpt-5.5",
            displayName: "GPT-5.5",
            defaultReasoningEffort: "medium",
            supportedReasoningEfforts: [
              { reasoningEffort: "low", description: "Low" },
              { reasoningEffort: "medium", description: "Medium" },
              { reasoningEffort: "xhigh", description: "Extra high" },
            ],
            isDefault: true,
          },
        ],
      });
    });
  });

  describe("session.model", () => {
    it("lands the harness's verbatim report on llmModel", () => {
      // The harness's model report (the launch's own model, or an in-pane
      // /model switch) arrives as session.model; the reported-model slot
      // follows it VERBATIM, and neither the sticky preference nor the
      // request is touched.
      useChatStore.setState({
        conversationId: "conv_abc",
        sessionModelOverride: "sonnet",
        sessionModelSeeded: true,
        llmModel: null,
      });
      handleSessionEvent({
        type: "session_model",
        conversationId: "conv_abc",
        model: "system.ai.claude-sonnet-5",
      });
      const state = useChatStore.getState();
      expect(state.llmModel).toBe("system.ai.claude-sonnet-5");
      expect(state.sessionModelSeeded).toBe(false);
      expect(state.sessionModelOverride).toBe("sonnet");
    });

    it("ignores a model event from a different session", () => {
      useChatStore.setState({ conversationId: "conv_open", llmModel: "opus" });
      handleSessionEvent({
        type: "session_model",
        conversationId: "conv_other",
        model: "sonnet",
      });
      expect(useChatStore.getState().llmModel).toBe("opus");
    });

    it("does not resurrect a pending ask the report already settled", async () => {
      // The PATCH is held open while the runner drives and CONFIRMS the
      // switch, so the harness's session.model report usually arrives
      // BEFORE the PATCH resolves. The pending marker is set at ask time
      // and must never be re-set after the response — that stranded the
      // spinner until the hygiene timer.
      seedSession("conv_race", []);
      await useChatStore.getState().switchTo("conv_race");
      let releasePatch: ((r: Response) => void) | null = null;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const path = (typeof input === "string" ? input : input.toString()).split("?")[0];
        if (path === "/v1/sessions/conv_race" && init?.method === "PATCH") {
          return new Promise<Response>((resolve) => {
            releasePatch = resolve;
          });
        }
        return defaultFetchHandler(input, init);
      });

      const ask = useChatStore.getState().setModel("sonnet", { expectConfirmation: true });
      await tick();
      // Pending shows from the moment of the ask, not the response.
      expect(useChatStore.getState().pendingModelChange).toBe("sonnet");

      // The harness confirms while the PATCH is still open.
      handleSessionEvent(
        { type: "session_model", conversationId: "conv_race", model: "claude-sonnet-5" },
        "conv_race",
      );
      expect(useChatStore.getState().pendingModelChange).toBeNull();

      releasePatch!(mockResponse({ id: "conv_race", model_override: "sonnet" }));
      await ask;
      expect(useChatStore.getState().pendingModelChange).toBeNull();
      expect(useChatStore.getState().llmModel).toBe("claude-sonnet-5");
    });

    it("settles a pending switch — the report is the ask's outcome", () => {
      // A gear pick marked the ask pending; the harness's own report (in
      // either direction: the pick's confirmation OR an in-pane switch)
      // settles the indicator and flips the reported model.
      useChatStore.setState({
        conversationId: "conv_abc",
        llmModel: "claude-sonnet-5",
        pendingModelChange: "opus",
      });
      handleSessionEvent({
        type: "session_model",
        conversationId: "conv_abc",
        model: "claude-opus-4-10",
      });
      const state = useChatStore.getState();
      expect(state.llmModel).toBe("claude-opus-4-10");
      expect(state.pendingModelChange).toBeNull();
    });

    it("settles a pending switch on the not-applied error", () => {
      // The runner answered non-2xx (swallowed dialog / no bridge): the
      // server publishes the model_change_not_applied error. The pending
      // indicator clears; the reported model stays — the chip never lied.
      useChatStore.setState({
        conversationId: "conv_abc",
        llmModel: "claude-sonnet-5",
        pendingModelChange: "haiku",
      });
      handleSessionEvent({
        type: "error",
        source: "execution",
        toolName: null,
        error: {
          code: "model_change_not_applied",
          message: "The terminal was not switched to haiku.",
        },
      });
      const state = useChatStore.getState();
      expect(state.pendingModelChange).toBeNull();
      expect(state.llmModel).toBe("claude-sonnet-5");
    });

    it("settles a pending switch on the not-applied info notice item", () => {
      // A switch refused while the pane waits on the person arrives as a
      // persisted info-level error item rather than a live response.error.
      useChatStore.setState({
        conversationId: "conv_abc",
        llmModel: "claude-sonnet-5",
        pendingModelChange: "haiku",
      });
      handleSessionEvent({
        type: "error",
        source: "execution",
        toolName: null,
        itemId: "item_notice",
        responseId: "task_notice",
        error: {
          code: "model_change_not_applied",
          message: "The terminal was not switched to haiku.",
          level: "info",
        },
      });
      const state = useChatStore.getState();
      expect(state.pendingModelChange).toBeNull();
      expect(state.llmModel).toBe("claude-sonnet-5");
    });

    it("leaves pending state alone for unrelated errors", () => {
      useChatStore.setState({
        conversationId: "conv_abc",
        pendingModelChange: "haiku",
      });
      handleSessionEvent({
        type: "error",
        source: "execution",
        toolName: null,
        error: { code: "tool_failed", message: "boom" },
      });
      expect(useChatStore.getState().pendingModelChange).toBe("haiku");
    });
  });

  describe("session.reasoning_effort", () => {
    it("reflects a TUI-side effort switch in sessionReasoningEffort", () => {
      // A thinking-level change inside a native terminal arrives as
      // session.reasoning_effort; the effort picker must follow it.
      useChatStore.setState({ conversationId: "conv_abc", sessionReasoningEffort: "high" });
      handleSessionEvent({
        type: "session_reasoning_effort",
        conversationId: "conv_abc",
        reasoningEffort: "medium",
      });
      expect(useChatStore.getState().sessionReasoningEffort).toBe("medium");
    });

    it("reflects a terminal effort clear in sessionReasoningEffort", () => {
      useChatStore.setState({ conversationId: "conv_abc", sessionReasoningEffort: "medium" });
      handleSessionEvent({
        type: "session_reasoning_effort",
        conversationId: "conv_abc",
        reasoningEffort: null,
      });
      expect(useChatStore.getState().sessionReasoningEffort).toBeNull();
    });

    it("ignores an effort event from a different session", () => {
      useChatStore.setState({ conversationId: "conv_open", sessionReasoningEffort: "high" });
      handleSessionEvent({
        type: "session_reasoning_effort",
        conversationId: "conv_other",
        reasoningEffort: "medium",
      });
      expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
    });

    it("records a backgrounded conversation's effort switch on that conversation", () => {
      // The session-scoped value always lands, background included: a live entry
      // is never re-bound on return, so discarding the event left the picker
      // showing the wrong effort until a refresh. The app-global sticky pick is
      // still only adopted from the conversation on screen.
      bindConversationForTest("conv_effort_bg");
      bindConversationForTest("conv_effort_fg");
      useChatStore.setState({ sessionReasoningEffort: "high" });

      // Delivered by the backgrounded conversation's OWN stream, which is how
      // this arrives in production.
      handleSessionEvent(
        {
          type: "session_reasoning_effort",
          conversationId: "conv_effort_bg",
          reasoningEffort: "low",
        },
        "conv_effort_bg",
      );

      expect(conversationRegistry.peek("conv_effort_bg")!.getState().sessionReasoningEffort).toBe(
        "low",
      );
      // The visible conversation's sticky pick is untouched.
      expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
    });

    it("keeps a backgrounded reset-to-null scoped to its conversation", () => {
      bindConversationForTest("conv_effort_null_bg");
      bindConversationForTest("conv_effort_null_fg");
      useChatStore.setState({ sessionReasoningEffort: "high" });

      handleSessionEvent(
        {
          type: "session_reasoning_effort",
          conversationId: "conv_effort_null_bg",
          reasoningEffort: null,
        },
        "conv_effort_null_bg",
      );

      const entry = conversationRegistry.peek("conv_effort_null_bg")!.getState();
      expect(entry.sessionReasoningEffort).toBeNull();
      expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
    });
  });

  describe("session.collaboration_mode", () => {
    it("reflects a collaboration-mode event for the active session", () => {
      useChatStore.setState({ conversationId: "conv_abc", codexPlanMode: false });
      handleSessionEvent({
        type: "session_collaboration_mode",
        conversationId: "conv_abc",
        mode: "plan",
      });
      expect(useChatStore.getState().codexPlanMode).toBe(true);
    });

    it("ignores a collaboration-mode event from a different session", () => {
      useChatStore.setState({ conversationId: "conv_open", codexPlanMode: false });
      handleSessionEvent({
        type: "session_collaboration_mode",
        conversationId: "conv_other",
        mode: "plan",
      });
      expect(useChatStore.getState().codexPlanMode).toBe(false);
    });
  });

  describe("session.permission_mode", () => {
    it("moves the picker to a mode switched inside the terminal", () => {
      // A shift+tab in the Claude TUI emits no event of its own; the
      // forwarder observes the pane footer and the server republishes it
      // here, which is the only way the web picker learns about it.
      useChatStore.setState({ conversationId: "conv_abc", claudePermissionMode: "default" });
      handleSessionEvent({
        type: "session_permission_mode",
        conversationId: "conv_abc",
        permissionMode: "auto",
      });
      expect(useChatStore.getState().claudePermissionMode).toBe("auto");
    });

    it("hides the picker when the live mode is reported unknown", () => {
      // The unreadable-footer debounce maps to the state a reload shows.
      useChatStore.setState({ conversationId: "conv_abc", claudePermissionMode: "auto" });
      handleSessionEvent({
        type: "session_permission_mode",
        conversationId: "conv_abc",
        permissionMode: "unknown",
      });
      expect(useChatStore.getState().claudePermissionMode).toBe("");
    });

    it("ignores a permission-mode event from a different session", () => {
      // A late frame from an aborted stream must not retarget the open chat.
      useChatStore.setState({ conversationId: "conv_open", claudePermissionMode: "default" });
      handleSessionEvent({
        type: "session_permission_mode",
        conversationId: "conv_other",
        permissionMode: "plan",
      });
      expect(useChatStore.getState().claudePermissionMode).toBe("default");
    });
  });

  describe("session.codex_approval_mode", () => {
    it("moves the picker to an approval mode switched inside the TUI", () => {
      // A /permissions change in the Codex TUI emits no event of its own; the
      // forwarder observes thread/settings/updated and the server republishes
      // it here, which is the only way the web picker learns about it.
      useChatStore.setState({ conversationId: "conv_abc", codexApprovalMode: "" });
      handleSessionEvent({
        type: "session_codex_approval_mode",
        conversationId: "conv_abc",
        approvalMode: "approve-for-me",
      });
      expect(useChatStore.getState().codexApprovalMode).toBe("approve-for-me");
    });

    it("ignores an approval-mode event from a different session", () => {
      useChatStore.setState({ conversationId: "conv_open", codexApprovalMode: "ask-for-approval" });
      handleSessionEvent({
        type: "session_codex_approval_mode",
        conversationId: "conv_other",
        approvalMode: "full-access",
      });
      expect(useChatStore.getState().codexApprovalMode).toBe("ask-for-approval");
    });
  });

  describe("session.background_tasks", () => {
    it("sets and clears the composer's background tasks between turns", () => {
      useChatStore.setState({
        conversationId: "conv_abc",
        backgroundTaskCount: 0,
        backgroundTasks: [],
      });
      const tasks = [{ id: "proc_0", command: "npm run dev" }];
      handleSessionEvent({
        type: "session_background_tasks",
        conversationId: "conv_abc",
        backgroundTaskCount: 1,
        backgroundTasks: tasks,
      });
      expect(useChatStore.getState().backgroundTaskCount).toBe(1);
      expect(useChatStore.getState().backgroundTasks).toEqual(tasks);

      handleSessionEvent({
        type: "session_background_tasks",
        conversationId: "conv_abc",
        backgroundTaskCount: 0,
        backgroundTasks: [],
      });
      expect(useChatStore.getState().backgroundTaskCount).toBe(0);
      expect(useChatStore.getState().backgroundTasks).toEqual([]);
    });

    it("ignores background tasks of a different session", () => {
      useChatStore.setState({ conversationId: "conv_open", backgroundTaskCount: 0 });
      handleSessionEvent({
        type: "session_background_tasks",
        conversationId: "conv_other",
        backgroundTaskCount: 2,
        backgroundTasks: [],
      });
      expect(useChatStore.getState().backgroundTaskCount).toBe(0);
    });
  });

  describe("session.input.consumed", () => {
    it.each([false, true])(
      "does not consume an unsent model-switch draft (already mirrored=%s)",
      (alreadyMirrored) => {
        const event: SessionInputConsumedEvent = {
          type: "session_input_consumed",
          itemId: "msg_from_terminal",
          itemType: "message",
          data: { role: "user", content: [{ type: "input_text", text: "from the terminal" }] },
        };
        useChatStore.setState({ blocks: [], pendingUserMessages: [] });
        if (alreadyMirrored) handleSessionEvent(event);
        const pending: PendingUserMessage = {
          tempId: "pend_unsent",
          content: [{ type: "input_text", text: "waiting for the model switch" }],
          initialDraft: { text: "waiting for the model switch", files: [] },
        };
        useChatStore.setState({ pendingUserMessages: [pending] });

        handleSessionEvent(event);

        expect(useChatStore.getState().pendingUserMessages).toEqual([pending]);
        expect(useChatStore.getState().blocks).toMatchObject([
          { ctx: { itemId: event.itemId }, content: event.data.content },
        ]);
      },
    );

    it("promotes the oldest pending user message into blocks (FIFO, plain append)", () => {
      const existingAssistant: AnyBlock = {
        type: "text_done",
        ctx: {
          agent: null,
          depth: 0,
          turn: 0,
          timestamp: 0,
          responseId: "resp_prev",
          itemId: "msg_asst_prev",
        },
        fullText: "from a prior turn",
        hasCodeBlocks: false,
      };
      useChatStore.setState({
        blocks: [existingAssistant],
        pendingUserMessages: [
          { tempId: "pend_1", content: [{ type: "input_text", text: "first" }] },
          { tempId: "pend_2", content: [{ type: "input_text", text: "second" }] },
        ],
      });

      const event: SessionInputConsumedEvent = {
        type: "session_input_consumed",
        itemId: "msg_persisted_first",
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "first" }] },
      };
      handleSessionEvent(event);

      const state = useChatStore.getState();
      // Promotion is a plain append at the tail of `blocks` with the
      // server-assigned item id from the event. Order matters:
      // pre-existing blocks first, then the freshly committed user_message.
      expect(state.blocks).toHaveLength(2);
      expect(state.blocks[0]).toBe(existingAssistant);
      const promoted = state.blocks[1] as UserMessageBlock;
      expect(promoted.type).toBe("user_message");
      expect(promoted.ctx.itemId).toBe("msg_persisted_first");
      expect(promoted.content).toEqual([{ type: "input_text", text: "first" }]);
      // stableKey carries the popped optimistic temp id so the rendered
      // bubble keeps its React key (`user:pend_1`) across the
      // optimistic→committed swap — without it the key would change to
      // `user:msg_persisted_first`, remounting the node (the flink).
      expect(promoted.stableKey).toBe("pend_1");
      // Only the oldest pending entry is removed; the rest stays in FIFO order.
      expect(state.pendingUserMessages).toEqual([
        { tempId: "pend_2", content: [{ type: "input_text", text: "second" }] },
      ]);
    });

    it("clears the pending echo without re-appending when the committed item already rendered", () => {
      // Native-terminal race: the forwarder-mirrored user item reached
      // `blocks` (via the stream or a snapshot merge) BEFORE this
      // consumed event. Pre-fix, the handler bailed on the committed-item
      // guard without dropping the optimistic bubble, stranding a
      // duplicate user bubble at the transcript tail forever.
      const committed: AnyBlock = {
        type: "user_message",
        ctx: {
          agent: null,
          depth: 0,
          turn: 0,
          timestamp: 0,
          responseId: "resp_1",
          itemId: "msg_already_committed",
        },
        content: [{ type: "input_text", text: "hello" }],
      } as unknown as AnyBlock;
      useChatStore.setState({
        blocks: [committed],
        pendingUserMessages: [
          { tempId: "pend_1", content: [{ type: "input_text", text: "hello" }], posted: true },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_already_committed",
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "hello" }] },
      });

      const state = useChatStore.getState();
      // No second copy appended — the committed block stands alone.
      expect(state.blocks).toHaveLength(1);
      expect(state.blocks[0]).toBe(committed);
      // And the optimistic echo is acked away, not stranded.
      expect(state.pendingUserMessages).toEqual([]);
    });

    it("drops the exact named pending entry when the committed item already rendered", () => {
      // Same race, but the server names the drained entry via
      // clearedPendingId — the precise match must win over FIFO.
      const committed: AnyBlock = {
        type: "user_message",
        ctx: {
          agent: null,
          depth: 0,
          turn: 0,
          timestamp: 0,
          responseId: "resp_1",
          itemId: "msg_committed_2",
        },
        content: [{ type: "input_text", text: "second" }],
      } as unknown as AnyBlock;
      useChatStore.setState({
        blocks: [committed],
        pendingUserMessages: [
          { tempId: "pend_a", content: [{ type: "input_text", text: "first" }] },
          { tempId: "pend_b", content: [{ type: "input_text", text: "second" }] },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_committed_2",
        itemType: "message",
        clearedPendingId: "pend_b",
        data: { role: "user", content: [{ type: "input_text", text: "second" }] },
      });

      const state = useChatStore.getState();
      expect(state.blocks).toHaveLength(1);
      expect(state.pendingUserMessages).toEqual([
        { tempId: "pend_a", content: [{ type: "input_text", text: "first" }] },
      ]);
    });

    it("holds the pending head back when the committed item is a mirrored interrupt marker", () => {
      // Claude's own `[Request interrupted by user]` record owns no
      // pending entry and arrives with clearedPendingId unset. A snapshot
      // merge can commit it into `blocks` before its consumed event, so it
      // lands on the committed-item branch. A genuine queued message sits
      // at the pending head — dropping it here (the FIFO fallback without a
      // marker guard) would make the user's in-flight bubble vanish. The
      // marker must not steal that slot, matching the promote path below.
      const committedMarker: AnyBlock = {
        type: "user_message",
        ctx: {
          agent: null,
          depth: 0,
          turn: 0,
          timestamp: 0,
          responseId: "resp_1",
          itemId: "msg_interrupt",
        },
        content: [{ type: "input_text", text: "[Request interrupted by user]" }],
      } as unknown as AnyBlock;
      useChatStore.setState({
        blocks: [committedMarker],
        pendingUserMessages: [
          { tempId: "pend_real", content: [{ type: "input_text", text: "still sending" }] },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_interrupt",
        itemType: "message",
        // No clearedPendingId — the server never drains a pending entry for
        // the CLI's synthetic interrupt record.
        data: {
          role: "user",
          content: [{ type: "input_text", text: "[Request interrupted by user]" }],
        },
      });

      const state = useChatStore.getState();
      // The real message's optimistic bubble survives.
      expect(state.pendingUserMessages).toEqual([
        { tempId: "pend_real", content: [{ type: "input_text", text: "still sending" }] },
      ]);
      // No second copy appended — the committed marker stands alone.
      expect(state.blocks).toHaveLength(1);
      expect(state.blocks[0]).toBe(committedMarker);
    });

    it("threads the event's createdBy onto the promoted committed block", () => {
      // Multi-user attribution: the consumed event carries the human
      // author; the promoted block's ctx.createdBy must reflect it so
      // the bubble shows the author label. Absent => no label.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [{ tempId: "pend_1", content: [{ type: "input_text", text: "hi" }] }],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_1",
        itemType: "message",
        createdBy: "alice@example.com",
        data: { role: "user", content: [{ type: "input_text", text: "hi" }] },
      });

      const promoted = useChatStore.getState().blocks[0] as UserMessageBlock;
      expect(promoted.ctx.createdBy).toBe("alice@example.com");
      // stableKey still carries the optimistic temp id (no remount on swap).
      expect(promoted.stableKey).toBe("pend_1");
    });

    it("keeps a consumed message's origin, so a /loop tick's bubble can be labelled", () => {
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_tick",
        itemType: "message",
        data: {
          role: "user",
          origin: "loop",
          user_authored: true,
          content: [{ type: "input_text", text: "check CI" }],
        },
      });

      const [tickBlock] = useChatStore.getState().blocks as UserMessageBlock[];
      expect(tickBlock).toMatchObject({ type: "user_message", origin: "loop" });
    });

    it("promotes using server file_ids, replacing 'pending:' placeholders", () => {
      // When the user attaches an image, the optimistic pending block carries
      // a "pending:<filename>" file_id as a placeholder. Once the server
      // confirms the upload via session_input_consumed, the committed block
      // must use the real server-assigned file_id so the <img> renders
      // immediately — without requiring a page refresh.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [
          {
            tempId: "pend_1",
            content: [
              { type: "input_image", file_id: "pending:photo.png", filename: "photo.png" },
              { type: "input_text", text: "look at this" },
            ],
          },
        ],
      });

      const event: SessionInputConsumedEvent = {
        type: "session_input_consumed",
        itemId: "msg_persisted_1",
        itemType: "message",
        data: {
          role: "user",
          content: [
            { type: "input_image", file_id: "file_abc123", filename: "photo.png" },
            { type: "input_text", text: "look at this" },
          ],
        },
      };
      handleSessionEvent(event);

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      const promoted = state.blocks[0] as UserMessageBlock;
      expect(promoted.type).toBe("user_message");
      expect(promoted.ctx.itemId).toBe("msg_persisted_1");
      // Real file_id from the server — not the "pending:" placeholder.
      expect(promoted.content).toEqual([
        { type: "input_image", file_id: "file_abc123", filename: "photo.png" },
        { type: "input_text", text: "look at this" },
      ]);
    });

    it("renders a cross-client user message when nothing is pending", () => {
      const existingBlocks: AnyBlock[] = [
        {
          type: "text_done",
          ctx: {
            agent: null,
            depth: 0,
            turn: 0,
            timestamp: 0,
            responseId: "resp_prev",
            itemId: "msg_asst",
          },
          fullText: "prior",
          hasCodeBlocks: false,
        },
      ];
      useChatStore.setState({
        blocks: existingBlocks,
        pendingUserMessages: [],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_from_other_client",
        itemType: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: "from web UI" }],
        },
      });

      const after = useChatStore.getState();
      expect(after.blocks).toHaveLength(2);
      expect(after.blocks[0]).toBe(existingBlocks[0]);
      const promoted = after.blocks[1] as UserMessageBlock;
      expect(promoted.type).toBe("user_message");
      expect(promoted.ctx.itemId).toBe("msg_from_other_client");
      expect(promoted.content).toEqual([{ type: "input_text", text: "from web UI" }]);
      expect(after.pendingUserMessages).toEqual([]);
    });

    it("threads createdBy onto a cross-client user message for live attribution", () => {
      // created_by on the live event sets ctx.createdBy immediately, so a
      // collaborator's message is labeled without waiting for a refresh.
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_from_collab",
        itemType: "message",
        createdBy: "bob@example.com",
        data: { role: "user", content: [{ type: "input_text", text: "from bob" }] },
      });

      const promoted = useChatStore.getState().blocks[0] as UserMessageBlock;
      expect(promoted.ctx.createdBy).toBe("bob@example.com");
    });

    it("leaves ctx.createdBy unset when the event omits an author", () => {
      // No created_by (agent/system items, single-user "local") must not
      // produce a label; ctx.createdBy stays undefined rather than null.
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_no_author",
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "anon" }] },
      });

      const promoted = useChatStore.getState().blocks[0] as UserMessageBlock;
      expect(promoted.ctx.createdBy).toBeUndefined();
    });

    it("dedupes repeated consumed events for the same item id", () => {
      const existing: UserMessageBlock = {
        type: "user_message",
        ctx: {
          agent: null,
          depth: 0,
          turn: 0,
          timestamp: 0,
          responseId: "",
          itemId: "msg_replayed_prompt",
        },
        content: [{ type: "input_text", text: "run tests" }],
      };
      useChatStore.setState({
        blocks: [existing],
        pendingUserMessages: [],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_replayed_prompt",
        itemType: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: "run tests" }],
        },
      });

      const after = useChatStore.getState();
      // A replayed live event must not append another user bubble.
      // Refresh hydrates from the canonical snapshot and shows one item;
      // this assertion keeps the live view equally idempotent.
      expect(after.blocks).toEqual([existing]);
      expect(after.pendingUserMessages).toEqual([]);
    });

    it.each([undefined, false, true])(
      "ignores meta input (user_authored=%s) without consuming pending user messages",
      (userAuthored) => {
        const existingBlocks: AnyBlock[] = [];
        useChatStore.setState({
          blocks: existingBlocks,
          pendingUserMessages: [
            { tempId: "pend_1", content: [{ type: "input_text", text: "visible pending" }] },
          ],
        });

        handleSessionEvent({
          type: "session_input_consumed",
          itemId: "msg_meta",
          itemType: "message",
          isMeta: true,
          data: {
            role: "user",
            is_meta: true,
            content: [{ type: "input_text", text: "<skill>hidden</skill>" }],
            ...(userAuthored === undefined ? {} : { user_authored: userAuthored }),
          },
        });

        const after = useChatStore.getState();
        expect(after.blocks).toBe(existingBlocks);
        expect(after.pendingUserMessages).toEqual([
          { tempId: "pend_1", content: [{ type: "input_text", text: "visible pending" }] },
        ]);
      },
    );

    it("renders a meta background-task wake as a system marker without consuming pending", () => {
      // Claude Code resumes on a finished background task with no human
      // message; the forwarder mirrors the notification as a meta user
      // item. It must land as a `[System: …]` boundary (so the finished
      // answer keeps its own bubble) and must not pop a queued web message.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [
          { tempId: "pend_1", content: [{ type: "input_text", text: "visible pending" }] },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_wake",
        itemType: "message",
        isMeta: true,
        data: {
          role: "user",
          is_meta: true,
          content: [
            {
              type: "input_text",
              text: [
                "<task-notification>",
                "<task-id>b3f9a2c1d</task-id>",
                "<status>completed</status>",
                "<summary>Background command completed (exit code 0)</summary>",
                "</task-notification>",
              ].join("\n"),
            },
          ],
        },
      });

      const after = useChatStore.getState();
      expect(after.blocks).toHaveLength(1);
      expect(after.blocks[0]!.type).toBe("user_message");
      expect(after.blocks[0]!.ctx.itemId).toBe("msg_wake");
      expect((after.blocks[0] as UserMessageBlock).content).toEqual([
        {
          type: "input_text",
          text:
            "[System: background task b3f9a2c1d completed]\n" +
            "Background command completed (exit code 0)",
        },
      ]);
      expect(after.pendingUserMessages).toEqual([
        { tempId: "pend_1", content: [{ type: "input_text", text: "visible pending" }] },
      ]);
    });

    const teamContent = [
      {
        type: "input_text" as const,
        text: '<teammate-message teammate_id="reviewer">Review this</teammate-message>',
      },
    ];
    it.each([
      {},
      { createdBy: "alice@example.com" },
      { userAuthored: true },
      { clearedPendingId: "xml" },
    ])("requires human provenance before acknowledging a team-shaped prompt: %j", (authorship) => {
      const pending = [{ tempId: "xml", content: teamContent }];
      useChatStore.setState({ blocks: [], pendingUserMessages: pending });
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_xml",
        itemType: "message",
        ...authorship,
        data: { role: "user", content: teamContent, user_authored: "userAuthored" in authorship },
      });
      const human = Object.keys(authorship).length > 0;
      expect(useChatStore.getState().pendingUserMessages).toEqual(human ? [] : pending);
      expect(useChatStore.getState().blocks).toMatchObject(
        human
          ? [
              {
                type: "user_message",
                ctx: { itemId: "msg_xml" },
                stableKey: "xml",
                content: teamContent,
              },
            ]
          : [],
      );
    });

    it.each([false, true])(
      "keeps unrelated input queued with named acknowledgement = %s",
      (named) => {
        const unrelated = {
          tempId: "other",
          content: [{ type: "input_text" as const, text: "Still queued" }],
        };
        useChatStore.setState({
          blocks: [],
          pendingUserMessages: [
            unrelated,
            ...(named ? [{ tempId: "xml", content: teamContent }] : []),
          ],
        });
        const event: SessionInputConsumedEvent = {
          type: "session_input_consumed",
          itemId: "msg_xml",
          itemType: "message",
          ...(named ? { clearedPendingId: "xml" } : {}),
          data: { role: "user", content: teamContent, user_authored: true },
        };
        handleSessionEvent(event);
        handleSessionEvent(event);
        expect(useChatStore.getState().pendingUserMessages).toEqual([unrelated]);
        expect(useChatStore.getState().blocks).toMatchObject([
          { type: "user_message", ctx: { itemId: "msg_xml" }, content: teamContent },
        ]);
      },
    );

    it("is a no-op for non-message item types (e.g. function_call_output from other client)", () => {
      const existingBlocks: AnyBlock[] = [];
      useChatStore.setState({ blocks: existingBlocks, pendingUserMessages: [] });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "fnout_xyz",
        itemType: "function_call_output",
        data: {},
      });

      const after = useChatStore.getState();
      expect(after.blocks).toBe(existingBlocks);
    });

    it("drops the entry named by clearedPendingId, not the FIFO head", () => {
      // After a rebind the optimistic bubbles are keyed by the SERVER
      // pending id (from the snapshot / adopted on POST). The server
      // tells us exactly which entry a consumed message drained, so we
      // must drop THAT one — even when it isn't the oldest. Dropping the
      // head here would clear the wrong bubble.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [
          { tempId: "pending_old", content: [{ type: "input_text", text: "older" }] },
          { tempId: "pending_new", content: [{ type: "input_text", text: "newer" }] },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_newer",
        itemType: "message",
        clearedPendingId: "pending_new",
        data: {
          role: "user",
          origin: "loop",
          content: [{ type: "input_text", text: "newer" }],
        },
      });

      const state = useChatStore.getState();
      // The id-named entry is promoted; the older one stays pending.
      expect(state.pendingUserMessages).toEqual([
        { tempId: "pending_old", content: [{ type: "input_text", text: "older" }] },
      ]);
      const promoted = state.blocks[0] as UserMessageBlock;
      expect(promoted.ctx.itemId).toBe("msg_newer");
      expect(promoted.content).toEqual([{ type: "input_text", text: "newer" }]);
      // A /loop run's label survives the promotion.
      expect(promoted.origin).toBe("loop");
    });

    it("drops the matched entry by id even when the consumed text was reformatted", () => {
      // Regression: a queued message with a reply-quote is POSTed as a
      // "> blockquote" preamble, but the native transcript round-trips it
      // back as differently-formatted text. The earlier text-match guard
      // failed to recognize them as the same message, so the entry never
      // drained — the message double-rendered (committed + stranded
      // pending) and survived reload. Promotion is now by id (the server
      // names the drained FIFO entry), independent of the text, so the
      // reformatted consumed event still clears the exact bubble.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [
          {
            tempId: "pending_quoted",
            content: [{ type: "input_text", text: "> quoted line\n\nIs this the only trigger?" }],
          },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_quoted",
        itemType: "message",
        clearedPendingId: "pending_quoted",
        // Reformatted by the transcript — no blockquote markers, collapsed
        // whitespace. A text comparison against the pending entry fails.
        data: {
          role: "user",
          content: [{ type: "input_text", text: "quoted line Is this the only trigger?" }],
        },
      });

      const state = useChatStore.getState();
      // Exactly one committed bubble, no stranded pending entry.
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks).toHaveLength(1);
      const promoted = state.blocks[0] as UserMessageBlock;
      expect(promoted.ctx.itemId).toBe("msg_quoted");
      // Committed bubble shows the server's (reformatted) content.
      expect(promoted.content).toEqual([
        { type: "input_text", text: "quoted line Is this the only trigger?" },
      ]);
    });

    it("FIFO-promotes the head regardless of text when clearedPendingId is absent", () => {
      // Race / cross-client: the consumed event arrives before the POST
      // response let the sender adopt the server id (so no id match), or
      // it carries no cleared id. The head is promoted by FIFO order
      // WITHOUT comparing text — a text guard would strand a reformatted
      // message as a duplicate (the bug this regression guards). Here the
      // event text differs from the pending entry, yet the head drains.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [
          {
            tempId: "pend_local",
            content: [{ type: "input_text", text: "> q\n\nthe original draft" }],
          },
        ],
      });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_hi",
        itemType: "message",
        clearedPendingId: null,
        data: { role: "user", content: [{ type: "input_text", text: "the original draft" }] },
      });

      const state = useChatStore.getState();
      // Head drained (not stranded), exactly one committed bubble.
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks).toHaveLength(1);
      expect((state.blocks[0] as UserMessageBlock).ctx.itemId).toBe("msg_hi");
    });

    it.each([
      ["names no pending entry", null],
      ["names an entry this client never held", "pending_tick"],
    ])("a /loop run that %s leaves the user's own pending message alone", (_, cleared) => {
      // A tick queued behind a busy turn is consumed before the message the user sent
      // after it. It was never an optimistic bubble here, so the FIFO head is not its.
      const mine = {
        tempId: "pend_mine",
        content: [
          { type: "input_image" as const, file_id: "file_1", filename: "shot.png" },
          { type: "input_text" as const, text: "look at this" },
        ],
      };
      useChatStore.setState({ blocks: [], pendingUserMessages: [mine] });

      handleSessionEvent({
        type: "session_input_consumed",
        itemId: "msg_tick",
        itemType: "message",
        clearedPendingId: cleared,
        data: { role: "user", origin: "loop", content: [{ type: "input_text", text: "check CI" }] },
      });

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([mine]);
      const [tickBlock] = state.blocks as UserMessageBlock[];
      expect(tickBlock).toMatchObject({ type: "user_message", origin: "loop" });
      expect(tickBlock?.content).toEqual([{ type: "input_text", text: "check CI" }]);
    });

    it("a replayed /loop run leaves the user's own pending message alone", () => {
      // The run is already committed, e.g. its mirrored item beat this event through the
      // stream. Acknowledging it again must not drop the message the user has pending.
      const tickEvent: SessionInputConsumedEvent = {
        type: "session_input_consumed",
        itemId: "msg_tick",
        itemType: "message",
        clearedPendingId: null,
        data: { role: "user", origin: "loop", content: [{ type: "input_text", text: "check CI" }] },
      };
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });
      handleSessionEvent(tickEvent);
      const mine = { tempId: "pend_mine", content: [{ type: "input_text" as const, text: "hi" }] };
      useChatStore.setState({ pendingUserMessages: [mine] });

      handleSessionEvent(tickEvent);

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([mine]);
      expect(state.blocks).toHaveLength(1);
    });
  });

  describe("slash_command (claude-native skill / surfaced command)", () => {
    it("pops the FIFO head of pendingUserMessages so the optimistic bubble clears", () => {
      // Claude-native skips `session.input.consumed` for slash invocations;
      // the slash_command output_item is the only ack, so it must clear
      // the optimistic bubble that `send` parked in `pendingUserMessages`.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [
          { tempId: "pend_1", content: [{ type: "input_text", text: "/mlflow-bug" }] },
          { tempId: "pend_2", content: [{ type: "input_text", text: "next" }] },
        ],
      });

      const event: StreamEvent = {
        type: "slash_command",
        kind: "skill",
        name: "mlflow-bug",
        arguments: "",
        output: null,
        agentName: "claude-native-ui",
        itemId: "item_slash_1",
        responseId: "resp_slash_1",
      };
      handleSessionEvent(event);

      expect(useChatStore.getState().pendingUserMessages).toEqual([
        { tempId: "pend_2", content: [{ type: "input_text", text: "next" }] },
      ]);
    });

    it("is a no-op when pendingUserMessages is empty (observing client)", () => {
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });

      const event: StreamEvent = {
        type: "slash_command",
        kind: "command",
        name: "clear",
        arguments: "",
        output: null,
        agentName: "claude-native-ui",
        itemId: "item_slash_2",
        responseId: "resp_slash_2",
      };
      handleSessionEvent(event);

      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    });

    const command = (clearedPendingId: string | null, name = "review"): StreamEvent => ({
      type: "slash_command",
      kind: "skill",
      name,
      arguments: "the parser",
      output: null,
      agentName: "claude-native-ui",
      clearedPendingId,
      itemId: "item_slash_named",
      responseId: "resp_slash_named",
    });
    const mine: PendingUserMessage = {
      tempId: "pend_mine",
      pendingId: "pending_mine",
      posted: true,
      content: [{ type: "input_text", text: "also check the logs" }],
    };
    const queuedRun: PendingUserMessage = {
      tempId: "pending_loop",
      replayed: true,
      content: [{ type: "input_text", text: "/review the parser" }],
    };

    it.each<[string, PendingUserMessage[], string | null]>([
      // The run has no bubble here, so the message the user sent meanwhile is not its.
      ["a /loop run recorded as a command", [mine], "pending_loop"],
      ["a /loop run this tab replayed as pending", [mine, queuedRun], "pending_loop"],
      ["a command typed in the terminal", [mine], null],
    ])("%s leaves the user's own pending message alone", (_, pending, cleared) => {
      useChatStore.setState({ blocks: [], pendingUserMessages: pending });

      handleSessionEvent(command(cleared));

      expect(useChatStore.getState().pendingUserMessages).toEqual([mine]);
    });

    it("settles the bubble the receipt names, not the oldest one", () => {
      const typedCommand: PendingUserMessage = {
        tempId: "pend_command",
        pendingId: "pending_command",
        posted: true,
        content: [{ type: "input_text", text: "/review the parser" }],
      };
      useChatStore.setState({ blocks: [], pendingUserMessages: [mine, typedCommand] });

      handleSessionEvent(command("pending_command"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([mine]);
    });

    it.each(["review", "tools:review"])(
      "uses only a unique posted local command after correlation expires (%s)",
      (name) => {
        const typed = {
          ...mine,
          content: [{ type: "input_text" as const, text: "/review the parser" }],
        };
        const draft = {
          ...typed,
          tempId: "draft",
          initialDraft: { text: "/review the parser", files: [] },
        };
        const inflight = { ...typed, tempId: "inflight", posted: false };
        useChatStore.setState({ pendingUserMessages: [mine, queuedRun, draft, inflight, typed] });
        handleSessionEvent(command(null, name));
        expect(useChatStore.getState().pendingUserMessages).toEqual([
          mine,
          queuedRun,
          draft,
          inflight,
        ]);
        // A duplicate receipt cannot settle the next identical submission.
        useChatStore.setState({ pendingUserMessages: [typed] });
        handleSessionEvent(command(null, name));
        expect(useChatStore.getState().pendingUserMessages).toEqual([typed]);
      },
    );

    it.each(["review", "tools:review"])(
      "leaves ambiguous duplicates and another author's command alone (%s)",
      (name) => {
        const typed = {
          ...mine,
          author: "owner@example.com",
          content: [{ type: "input_text" as const, text: "/review the parser" }],
        };
        const later = {
          ...typed,
          tempId: "later",
          pendingId: "pending_later",
          content: [{ type: "input_text" as const, text: `/${name} the parser` }],
        };
        useChatStore.setState({ pendingUserMessages: [typed, later] });
        handleSessionEvent(command(null, name));
        expect(useChatStore.getState().pendingUserMessages).toEqual([typed, later]);
        useChatStore.setState({ settledCommandIds: [], pendingUserMessages: [typed] });
        handleSessionEvent({
          ...command(null),
          name,
          createdBy: "editor@example.com",
        } as StreamEvent);
        expect(useChatStore.getState().pendingUserMessages).toEqual([typed]);
      },
    );

    it("settles a command whose receipt beat its POST acknowledgement", async () => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
        pendingUserMessages: [mine],
      });
      let resolvePost: (() => void) | null = null;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (
          String(input).endsWith("/v1/sessions/conv_existing/events") &&
          init?.method === "POST"
        ) {
          return new Promise<Response>((resolve) => {
            resolvePost = () =>
              resolve(mockResponse({ queued: true, pending_id: "pending_command" }));
          });
        }
        return defaultFetchHandler(input, init);
      });
      const sending = useChatStore.getState().send("/review the parser", "agent_xyz");
      await vi.waitFor(() => expect(resolvePost).not.toBeNull());

      // The bubble has no server id yet, so the receipt can't name it: nothing moves.
      handleSessionEvent(command("pending_command"));
      expect(useChatStore.getState().pendingUserMessages).toHaveLength(2);

      resolvePost!();
      await sending;
      expect(useChatStore.getState().pendingUserMessages).toEqual([mine]);
    });
  });

  describe("terminal_command (claude-native !cmd)", () => {
    const shellEvent = (kind: "input" | "output", command = "ls"): TerminalCommandEvent => ({
      type: "terminal_command",
      kind,
      input: kind === "input" ? command : null,
      stdout: kind === "output" ? "a.txt" : null,
      stderr: null,
      itemId: `item_shell_${kind}`,
      responseId: "resp_shell_1",
    });
    const bubble = (tempId: string, text: string) => ({
      tempId,
      content: [{ type: "input_text" as const, text }],
    });
    const receipt = (itemId: string, text: string, clearedPendingId: string): StreamEvent => ({
      type: "session_input_consumed",
      itemId,
      itemType: "message",
      clearedPendingId,
      data: { role: "user", content: [{ type: "input_text", text }], user_authored: true },
    });
    // A sent bubble keeps its client key; the server's pending id rides along.
    const sent = (n: number, text: string) => ({
      ...bubble(`pend_${n}`, text),
      posted: true,
      pendingId: `pending_${n}`,
    });

    it.each([
      { submission: { pendingId: "pending_2" }, stableId: undefined },
      { submission: { pendingId: "pending_2", stableId: "submit_2" }, stableId: "submit_2" },
    ])(
      "settles the named submission among identical commands: $submission",
      ({ submission, stableId }) => {
        const first = sent(1, "!ls");
        const second = {
          ...sent(2, "!ls"),
          pendingId: stableId ? undefined : "pending_2",
          stableId,
        };
        useChatStore.setState({ pendingUserMessages: [first, second] });
        const event = { ...shellEvent("input"), submission };
        handleSessionEvent(event);
        handleSessionEvent(event);
        expect(useChatStore.getState().pendingUserMessages).toEqual([first]);
        handleSessionEvent(receipt("legacy_second", "!ls", "pending_2"));
        expect(useChatStore.getState().pendingUserMessages).toEqual([first]);
      },
    );

    it.each([{}, { pendingId: "another_client" }])(
      "does not guess from text when submission is %j",
      (submission) => {
        const pending = [sent(1, "!ls")];
        useChatStore.setState({ pendingUserMessages: pending });
        handleSessionEvent({ ...shellEvent("input"), submission });
        expect(useChatStore.getState().pendingUserMessages).toEqual(pending);
      },
    );

    it.each([true, false])(
      "settles already-restored send drafts only by stable ID (match: %s)",
      (matches) => {
        const stableId = "a".repeat(32);
        const failed = { conversationId: "conv_existing", stableId, text: "!ls", files: [] };
        const restored = { ...failed, delivered: false };
        useChatStore.setState({
          failedSendDraft: failed,
          restoredSendDraft: restored,
          pendingRetryStableId: stableId,
        });
        handleSessionEvent({
          ...shellEvent("input"),
          submission: { pendingId: "pending_shell", stableId: matches ? stableId : "b".repeat(32) },
        });
        const state = useChatStore.getState();
        expect(state.failedSendDraft).toEqual(matches ? null : failed);
        expect(state.restoredSendDraft).toEqual({ ...restored, delivered: matches });
        expect(state.pendingRetryStableId).toBe(matches ? null : stableId);
      },
    );

    it("does not give a later same-text receipt credit for a modern shell", () => {
      useChatStore.setState({ pendingUserMessages: [sent(1, "!ls")] });
      handleSessionEvent({ ...shellEvent("input"), submission: { pendingId: "pending_1" } });
      useChatStore.setState({
        pendingUserMessages: [sent(2, "!ls"), sent(3, "thanks"), sent(4, "more")],
      });
      handleSessionEvent(receipt("skipped_second", "!ls", "pending_2"));
      handleSessionEvent(receipt("thanks", "thanks", "pending_3"));
      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(4, "more")]);
    });

    it("pops the queued bubble whose command was mirrored", () => {
      // A `!cmd` runs as a shell command, so no `session.input.consumed`
      // follows. The server settles the entry whose text is that command; the
      // matching bubble must clear with it, or the next message's receipt would
      // pop this one and strand its own.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [bubble("pend_1", "!ls"), bubble("pend_2", "next")],
      });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([bubble("pend_2", "next")]);
    });

    it("pops only the `!ls` bubble when it is queued behind a plain message", () => {
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [bubble("pend_1", "fix the bug"), bubble("pend_2", "!ls")],
      });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([
        bubble("pend_1", "fix the bug"),
      ]);
    });

    it("pops nothing for a command typed in the terminal", () => {
      // No web bubble is that command, so the queued messages are still queued.
      const pending = [
        bubble("pend_1", "fix the bug"),
        bubble("pend_2", "!ls"),
        bubble("pend_3", "next"),
      ];
      useChatStore.setState({ blocks: [], pendingUserMessages: pending });

      handleSessionEvent(shellEvent("input", "pwd"));

      expect(useChatStore.getState().pendingUserMessages).toEqual(pending);
    });

    it.each([
      ["!  ls   -la", "ls -la"],
      ["!ls -la", "ls   -la"],
      ["! ls -la", "ls -la"],
    ])("matches %j against the mirrored command %j across spacing", (queued, command) => {
      useChatStore.setState({ blocks: [], pendingUserMessages: [bubble("pend_1", queued)] });

      handleSessionEvent(shellEvent("input", command));

      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    });

    it("pops the oldest of two identical commands", () => {
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [bubble("pend_1", "!ls"), bubble("pend_2", "! ls")],
      });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([bubble("pend_2", "! ls")]);
    });

    it("does not take a plain message that repeats the command for the shell command", () => {
      const pending = [bubble("pend_1", "ls")];
      useChatStore.setState({ blocks: [], pendingUserMessages: pending });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual(pending);
    });

    it("never pops an unsent draft", () => {
      const draft = {
        ...bubble("pend_draft", "!ls"),
        initialDraft: { text: "!ls", files: [] },
      };
      useChatStore.setState({ blocks: [], pendingUserMessages: [draft] });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([draft]);
    });

    it("matches nothing for an empty command", () => {
      const pending = [bubble("pend_1", "!")];
      useChatStore.setState({ blocks: [], pendingUserMessages: pending });

      handleSessionEvent(shellEvent("input", "  "));

      expect(useChatStore.getState().pendingUserMessages).toEqual(pending);
    });

    it("leaves pendingUserMessages alone on the output half", () => {
      const pending = [bubble("pend_1", "!ls")];
      useChatStore.setState({ blocks: [], pendingUserMessages: pending });

      handleSessionEvent(shellEvent("output"));

      expect(useChatStore.getState().pendingUserMessages).toEqual(pending);
    });

    it("is a no-op when pendingUserMessages is empty (observing client)", () => {
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    });

    it("keeps the next message's bubble through an older server's skip receipt", () => {
      // An older server never drains the `!cmd` entry: the next message's mirror
      // persists it as skipped, with a receipt naming the bubble popped above.
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [sent(1, "!echo hi"), sent(2, "thanks")],
      });

      handleSessionEvent(shellEvent("input", "echo hi"));
      handleSessionEvent(receipt("item_skipped_user", "!echo hi", "pending_1"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(2, "thanks")]);

      handleSessionEvent(receipt("item_thanks", "thanks", "pending_2"));

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks).toMatchObject([
        {
          type: "user_message",
          ctx: { itemId: "item_skipped_user" },
          content: [{ text: "!echo hi" }],
        },
        { type: "user_message", ctx: { itemId: "item_thanks" }, stableKey: "pend_2" },
      ]);
    });

    it("keeps every later bubble queued through the skip receipt", () => {
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [sent(1, "!echo hi"), sent(2, "thanks"), sent(3, "more")],
      });

      handleSessionEvent(shellEvent("input", "echo hi"));
      handleSessionEvent(receipt("item_skipped_user", "!echo hi", "pending_1"));
      handleSessionEvent(receipt("item_thanks", "thanks", "pending_2"));

      // "thanks" took its own bubble, so "more" stays visible until its mirror lands.
      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(3, "more")]);

      handleSessionEvent(receipt("item_more", "more", "pending_3"));

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks).toMatchObject([
        { ctx: { itemId: "item_skipped_user" } },
        { ctx: { itemId: "item_thanks" }, stableKey: "pend_2" },
        { ctx: { itemId: "item_more" }, stableKey: "pend_3" },
      ]);
    });

    it("keeps the next bubble when the skipped command's item already rendered", () => {
      // The forwarder-mirrored item beat its receipt into `blocks`.
      const rendered = {
        type: "user_message",
        ctx: {
          agent: null,
          depth: 0,
          turn: 0,
          timestamp: 0,
          responseId: "",
          itemId: "item_skipped",
        },
        content: [{ type: "input_text", text: "!echo hi" }],
      } as unknown as AnyBlock;
      useChatStore.setState({
        blocks: [rendered],
        pendingUserMessages: [sent(1, "!echo hi"), sent(2, "thanks")],
      });

      handleSessionEvent(shellEvent("input", "echo hi"));
      handleSessionEvent(receipt("item_skipped", "!echo hi", "pending_1"));

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([sent(2, "thanks")]);
      expect(state.blocks).toEqual([rendered]);
    });

    it("settles the head for a receipt naming an id no shell input cleared", () => {
      useChatStore.setState({
        blocks: [],
        pendingUserMessages: [sent(1, "!echo hi"), sent(2, "thanks")],
      });

      handleSessionEvent(shellEvent("input", "echo hi"));
      handleSessionEvent(receipt("item_thanks", "thanks", "pending_unknown"));

      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks).toMatchObject([{ ctx: { itemId: "item_thanks" }, stableKey: "pend_2" }]);
    });

    it("does not consume an identical later command on a replayed shell mirror", () => {
      useChatStore.setState({ pendingUserMessages: [sent(1, "!ls"), sent(2, "!ls")] });

      handleSessionEvent(shellEvent("input"));
      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(2, "!ls")]);
      handleSessionEvent({ ...shellEvent("input"), itemId: "item_shell_second" });
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    });

    it("does not consume a new send on a replay of an observed terminal command", () => {
      handleSessionEvent(shellEvent("input"));
      useChatStore.setState({ pendingUserMessages: [sent(1, "!ls")] });

      handleSessionEvent(shellEvent("input"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(1, "!ls")]);
    });

    it("keeps the next bubble through repeated legacy skip receipts", () => {
      useChatStore.setState({ pendingUserMessages: [sent(1, "!ls"), sent(2, "next")] });
      handleSessionEvent(shellEvent("input"));

      handleSessionEvent(receipt("item_skipped", "!ls", "pending_1"));
      handleSessionEvent(receipt("item_skipped", "!ls", "pending_1"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(2, "next")]);
      expect(useChatStore.getState().blocks).toHaveLength(1);
    });

    it("recognizes a legacy receipt that beats the shell POST acknowledgement", () => {
      useChatStore.setState({
        pendingUserMessages: [bubble("pend_unacked", "!ls"), sent(2, "next")],
      });
      handleSessionEvent(shellEvent("input"));

      handleSessionEvent(receipt("item_skipped", "!ls", "pending_unacked"));

      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(2, "next")]);
    });

    it("adopts the server id when the POST acknowledgement follows the shell mirror", async () => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
      });
      let resolvePost: (() => void) | null = null;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (
          String(input).endsWith("/v1/sessions/conv_existing/events") &&
          init?.method === "POST"
        ) {
          return new Promise<Response>((resolve) => {
            resolvePost = () =>
              resolve(mockResponse({ queued: true, pending_id: "pending_shell" }));
          });
        }
        return defaultFetchHandler(input, init);
      });
      const sending = useChatStore.getState().send("!ls", "agent_xyz");
      await vi.waitFor(() => expect(resolvePost).not.toBeNull());
      handleSessionEvent(shellEvent("input"));
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);

      resolvePost!();
      await sending;
      expect(useChatStore.getState().settledShellInputs).toMatchObject([
        { pendingId: "pending_shell" },
      ]);
      useChatStore.setState({ pendingUserMessages: [sent(2, "next")] });
      handleSessionEvent(receipt("item_skipped", "!ls", "pending_shell"));
      expect(useChatStore.getState().pendingUserMessages).toEqual([sent(2, "next")]);
    });

    it("records a sent `!cmd`'s server id so its skip receipt is recognised", async () => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
      });
      let posts = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (
          String(input).endsWith("/v1/sessions/conv_existing/events") &&
          init?.method === "POST"
        ) {
          posts += 1;
          return mockResponse({ queued: true, pending_id: `pending_${posts}` });
        }
        return defaultFetchHandler(input, init);
      });
      await useChatStore.getState().send("!echo hi", "agent_xyz");
      await useChatStore.getState().send("thanks", "agent_xyz");

      handleSessionEvent(shellEvent("input", "echo hi"));
      handleSessionEvent(receipt("item_skipped_user", "!echo hi", "pending_1"));

      expect(useChatStore.getState().pendingUserMessages).toMatchObject([
        { content: [{ text: "thanks" }], pendingId: "pending_2" },
      ]);
    });
  });

  describe("session.interrupted", () => {
    it("sets activeResponse.state to 'cancelled'", () => {
      useChatStore.setState({
        activeResponse: { responseId: "resp_1", state: "streaming", error: null },
      });

      const event: SessionInterruptedEvent = {
        type: "session_interrupted",
        requestedAt: 1704067200,
      };
      handleSessionEvent(event);

      expect(useChatStore.getState().activeResponse).toEqual({
        responseId: "resp_1",
        state: "cancelled",
        error: null,
        completedAt: expect.any(Number),
      });
    });

    it("is a no-op when there is no active response", () => {
      useChatStore.setState({ activeResponse: null });
      handleSessionEvent({ type: "session_interrupted", requestedAt: 0 });
      expect(useChatStore.getState().activeResponse).toBeNull();
    });

    it("ignores a stop that names an older turn while a newer turn is active", () => {
      // Stop A's ack arrived after turn B started: it must not cancel B.
      useChatStore.setState({
        activeResponse: { responseId: "resp_b", state: "streaming", error: null },
      });

      handleSessionEvent({
        type: "session_interrupted",
        requestedAt: 0,
        responseId: "resp_a",
      });

      expect(useChatStore.getState().activeResponse).toEqual({
        responseId: "resp_b",
        state: "streaming",
        error: null,
      });
      expect(useChatStore.getState().interruptedResponseIds).toEqual(["resp_a"]);
    });

    it("cancels the active turn when the stop names it", () => {
      useChatStore.setState({
        activeResponse: { responseId: "resp_b", state: "streaming", error: null },
      });

      handleSessionEvent({
        type: "session_interrupted",
        requestedAt: 0,
        responseId: "resp_b",
      });

      expect(useChatStore.getState().activeResponse?.state).toBe("cancelled");
    });

    it.each([
      {
        case: "names no turn",
        activeResponse: { responseId: "resp_b", state: "streaming", error: null } as const,
        responseId: undefined,
        expectedResponseId: "resp_b",
      },
      {
        case: "finds no active turn",
        activeResponse: null,
        responseId: "resp_a",
        expectedResponseId: "resp_a",
      },
    ])(
      "keeps the event's meaning when the stop $case",
      ({ activeResponse, responseId, expectedResponseId }) => {
        useChatStore.setState({ activeResponse });

        handleSessionEvent({ type: "session_interrupted", requestedAt: 0, responseId });

        expect(useChatStore.getState().activeResponse).toMatchObject({
          responseId: expectedResponseId,
          state: "cancelled",
        });
      },
    );
  });

  describe("response.completed / response.failed (context ring)", () => {
    it("applies usage from a completed turn to tokensUsed", () => {
      useChatStore.setState({ tokensUsed: 2_000 });
      handleSessionEvent({
        type: "response_completed",
        response: {
          id: "resp_ok",
          status: "completed",
          model: "m",
          usage: {
            inputTokens: 100_000,
            outputTokens: 5,
            totalTokens: 100_005,
            contextTokens: 100_000,
          },
        },
      });
      expect(useChatStore.getState().tokensUsed).toBe(100_000);
    });

    it("applies usage from a FAILED turn to tokensUsed (meter must not freeze)", () => {
      // A turn that dies after the model call started still observed its
      // prompt size; the failed terminal event carries it. Pre-fix only
      // response_completed updated the ring, so a failed turn left it
      // frozen at the previous successful turn's value.
      useChatStore.setState({ tokensUsed: 2_000 });
      handleSessionEvent({
        type: "response_failed",
        response: {
          id: "resp_fail",
          status: "failed",
          model: "m",
          usage: {
            inputTokens: 100_000,
            outputTokens: 0,
            totalTokens: 100_000,
            contextTokens: 100_000,
          },
          error: { code: "RuntimeError", message: "inner executor error: auth failed" },
        },
      });
      expect(useChatStore.getState().tokensUsed).toBe(100_000);
    });

    it("leaves tokensUsed alone when a failed turn carries no usage", () => {
      // Executors that observed nothing before failing report usage: null —
      // the ring keeps the previous turn's value rather than zeroing.
      useChatStore.setState({ tokensUsed: 2_000 });
      handleSessionEvent({
        type: "response_failed",
        response: {
          id: "resp_fail2",
          status: "failed",
          model: "m",
          usage: null,
          error: { code: "RuntimeError", message: "boom" },
        },
      });
      expect(useChatStore.getState().tokensUsed).toBe(2_000);
    });
  });

  describe("compaction_failed", () => {
    it("removes every compaction_loading block, not just the most recent", () => {
      // A long compaction re-announces in_progress on every status poll, so
      // several loading blocks can be present when it fails. Any one left
      // behind strands a "Compacting…" spinner that never clears (there is
      // no marker on the failed path to clean it up later).
      const loading = (itemId: string): AnyBlock => ({
        type: "compaction_loading",
        ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_c", itemId },
      });
      const keep: AnyBlock = {
        type: "user_message",
        ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_1", itemId: "u1" },
        content: [{ type: "input_text", text: "preserved" }],
      };
      useChatStore.setState({
        conversationId: "conv_abc",
        blocks: [loading("cl_1"), keep, loading("cl_2")],
      });

      handleSessionEvent({ type: "compaction_failed" });

      expect(useChatStore.getState().blocks.map((b) => b.type)).toEqual(["user_message"]);
    });
  });

  describe("codex /side send", () => {
    it("neither bubbles in the parent nor latches it into Working", async () => {
      // The command is forked into a side chat, so this session runs nothing:
      // a bubble would sit unanswered and a "streaming" latch would never clear.
      seedSession("conv_codex_side", []);
      await useChatStore.getState().switchTo("conv_codex_side");
      useChatStore.setState({ sessionHarness: "codex-native", awaitingSideChatFor: null });

      await useChatStore.getState().send("/side what was my last message?", "agent_xyz");

      const after = useChatStore.getState();
      expect(after.pendingUserMessages).toHaveLength(0);
      expect(after.status).not.toBe("streaming");
      // armed, so the fork's session.created moves the user into it
      expect(after.awaitingSideChatFor).toBe("conv_codex_side");
    });

    it("disarms the latch when the /side send is refused", async () => {
      // Old host: the server refuses `/side` (400). The latch armed at send
      // time must clear, or the next ordinary sub-agent's session.created under
      // this parent would wrongly open as a side-chat tab.
      seedSession("conv_codex_side_fail", []);
      await useChatStore.getState().switchTo("conv_codex_side_fail");
      useChatStore.setState({ sessionHarness: "codex-native", awaitingSideChatFor: null });
      fetchMock.mockImplementation((input, init) => {
        const url = String(input);
        if (url.endsWith("/v1/sessions/conv_codex_side_fail/events")) {
          return mockResponse(
            { error: { code: "invalid_input", message: "host too old for side chat" } },
            { ok: false, status: 400 },
          );
        }
        return defaultFetchHandler(input, init);
      });

      const seen: string[] = [];
      await useChatStore
        .getState()
        .send("/side why", "agent_xyz", undefined, { onError: (m) => seen.push(m) });

      expect(seen).toEqual(["host too old for side chat"]);
      // Latch disarmed → a later ordinary child under this parent won't open a tab.
      expect(useChatStore.getState().awaitingSideChatFor).toBeNull();
    });

    it("still bubbles and latches for an ordinary message", async () => {
      seedSession("conv_codex_plain", []);
      await useChatStore.getState().switchTo("conv_codex_plain");
      useChatStore.setState({ sessionHarness: "codex-native", awaitingSideChatFor: null });

      await useChatStore.getState().send("hello", "agent_xyz");

      const after = useChatStore.getState();
      expect(after.pendingUserMessages).toHaveLength(1);
      expect(after.awaitingSideChatFor).toBeNull();
    });
  });

  describe("session.created", () => {
    it("opens the side chat the user asked for as a rail tab", () => {
      // `awaitingSideChatFor` is set when the command is sent; the fork's
      // session.created then opens it as a soft tab in the rail — no navigation,
      // the user stays in the main chat.
      useChatStore.setState({
        conversationId: "conv_parent",
        awaitingSideChatFor: "conv_parent",
        redirectToConversationId: null,
        sideChatToOpen: null,
      });

      handleSessionEvent({
        type: "session_created",
        conversationId: "conv_parent",
        childSessionId: "conv_side",
        agentId: "ag_xyz",
        parentSessionId: "conv_parent",
      } as SessionCreatedEvent);

      const after = useChatStore.getState();
      // The side chat opens in place (as a rail tab), so the user is NOT
      // navigated away from the main conversation.
      expect(after.redirectToConversationId).toBeNull();
      expect(after.sideChatToOpen).toEqual({ childId: "conv_side", parentId: "conv_parent" });
      // one-shot: a later spawn must not open another tab
      expect(after.awaitingSideChatFor).toBeNull();
    });

    it("does not open a tab for an agent-spawned sub-agent", () => {
      // awaitingSideChatFor is conversation-scoped, so bind a fresh conversation
      // to start it clean; sideChatToOpen is app-global, so reset and read it
      // globally.
      bindConversationForTest("conv_agent_spawn", { awaitingSideChatFor: null });
      useChatStore.setState({ redirectToConversationId: null, sideChatToOpen: null });

      handleSessionEvent({
        type: "session_created",
        conversationId: "conv_agent_spawn",
        childSessionId: "conv_child",
        agentId: "ag_xyz",
        parentSessionId: "conv_agent_spawn",
      } as SessionCreatedEvent);

      expect(useChatStore.getState().redirectToConversationId).toBeNull();
      expect(useChatStore.getState().sideChatToOpen).toBeNull();
    });

    it("opens the awaited side chat on the /side latch", () => {
      // The child arriving under the parent the user armed with /side is opened
      // as a rail tab.
      const parent = bindConversationForTest("conv_race", { awaitingSideChatFor: "conv_race" });
      useChatStore.setState({ redirectToConversationId: null, sideChatToOpen: null });

      handleSessionEvent({
        type: "session_created",
        conversationId: "conv_race",
        childSessionId: "conv_side",
        agentId: "ag_xyz",
        parentSessionId: "conv_race",
      } as SessionCreatedEvent);

      // sideChatToOpen is app-global; awaitingSideChatFor is the
      // conversation-scoped latch (read from the entry).
      expect(useChatStore.getState().redirectToConversationId).toBeNull();
      expect(useChatStore.getState().sideChatToOpen).toEqual({
        childId: "conv_side",
        parentId: "conv_race",
      });
      expect(parent.get().awaitingSideChatFor).toBeNull();
    });

    it("is a no-op (sub-agent rendering is future work — R8)", () => {
      useChatStore.setState({ awaitingSideChatFor: null });
      const before = useChatStore.getState();
      const event: SessionCreatedEvent = {
        type: "session_created",
        conversationId: "conv_parent",
        childSessionId: "conv_child",
        agentId: "ag_xyz",
        parentSessionId: "conv_parent",
      };
      handleSessionEvent(event);
      // Same reference — no setState call fired.
      expect(useChatStore.getState()).toBe(before);
    });
  });

  describe("routing by delivering stream", () => {
    // Events are routed by the stream that delivered them, not by their
    // payload: `session.input.consumed`, `session.interrupted` and others carry
    // no conversation id at all, so their contents cannot say where they belong.
    //
    // Each case asserts BOTH halves of that contract — the background
    // conversation receives the event, and the visible one is untouched.
    // Asserting only the second half is what let a bug through: a gate that
    // dropped every background write also left the visible conversation
    // untouched, so those events vanished (a user bubble whose consumed event
    // was dropped never committed, and stayed pinned below the assistant output
    // that arrived after it).
    let bg: ReturnType<typeof bindConversationForTest>;

    beforeEach(() => {
      // Bind conv_bg first, then conv_visible — so conv_bg is live in the
      // registry but backgrounded, exactly as after a switch.
      bg = bindConversationForTest("conv_bg");
      bindConversationForTest("conv_visible");
    });

    it("applies a status patch to the background conversation, not the visible one", () => {
      useChatStore.setState({ sessionStatus: "idle", status: "idle" });
      handleSessionEvent(
        { type: "session_status", conversationId: "conv_bg", status: "running" },
        "conv_bg",
      );
      // conv_bg's own turn lifecycle advances...
      expect(bg.get().sessionStatus).toBe("running");
      // ...while the visible conversation stays idle: a background agent's turn
      // must not light up this conversation's "Working…".
      expect(useChatStore.getState().sessionStatus).toBe("idle");
      expect(useChatStore.getState().status).toBe("idle");
    });

    it("applies a todo list to the background conversation, not the visible one", () => {
      useChatStore.setState({ todos: [] });
      const todos = [
        { content: "bg work", status: "in_progress" as const, activeForm: "Doing bg work" },
      ];
      handleSessionEvent({ type: "session_todos", conversationId: "conv_bg", todos }, "conv_bg");
      expect(bg.get().todos).toEqual(todos);
      expect(useChatStore.getState().todos).toEqual([]);
    });

    it("commits a background conversation's consumed input onto its own transcript", () => {
      // The regression this covers: `session.input.consumed` is the ONLY thing
      // that promotes an optimistic user bubble into committed `blocks`. Drop it
      // for a background conversation and the bubble never commits — it renders
      // as a permanent trailing bubble, below assistant output that arrived
      // after it, which reads as scrambled message ordering on return.
      bindConversationForTest("conv_bg", {
        blocks: [],
        pendingUserMessages: [
          { tempId: "pend_bg", content: [{ type: "input_text", text: "from background" }] },
        ],
      });
      bindConversationForTest("conv_visible");
      useChatStore.setState({ blocks: [], pendingUserMessages: [] });

      handleSessionEvent(
        {
          type: "session_input_consumed",
          itemId: "item_bg",
          itemType: "message",
          data: { role: "user", content: [{ type: "input_text", text: "from background" }] },
        },
        "conv_bg",
      );

      // Promoted on conv_bg: popped off pending, appended to its blocks.
      expect(bg.get().pendingUserMessages).toEqual([]);
      expect(bg.get().blocks.map((b) => b.ctx.itemId)).toEqual(["item_bg"]);
      // The visible conversation never sees it.
      expect(useChatStore.getState().blocks).toEqual([]);
    });

    it("applies a usage update to the background conversation, not the visible one", () => {
      useChatStore.setState({ tokensUsed: 100, sessionCostUsd: 1 });
      handleSessionEvent(
        {
          type: "session_usage",
          conversationId: "conv_bg",
          contextTokens: 99_999,
          totalCostUsd: 42,
        },
        "conv_bg",
      );
      expect(bg.get().tokensUsed).toBe(99_999);
      expect(bg.get().sessionCostUsd).toBe(42);
      expect(useChatStore.getState().tokensUsed).toBe(100);
      expect(useChatStore.getState().sessionCostUsd).toBe(1);
    });

    it("cancels the background conversation's own turn, never the visible one", () => {
      // `session.interrupted` also carries no conversation id.
      bindConversationForTest("conv_bg", {
        activeResponse: { responseId: "resp_bg", state: "streaming", error: null },
        interruptedResponseIds: [],
      });
      bindConversationForTest("conv_visible");
      useChatStore.setState({
        activeResponse: { responseId: "resp_visible", state: "streaming", error: null },
        interruptedResponseIds: [],
      });

      handleSessionEvent(
        { type: "session_interrupted", requestedAt: 0, responseId: "resp_bg" },
        "conv_bg",
      );

      // `toMatchObject`: main's turn lifecycle also stamps `completedAt`.
      expect(bg.get().activeResponse).toMatchObject({
        responseId: "resp_bg",
        state: "cancelled",
        error: null,
      });
      expect(bg.get().interruptedResponseIds).toEqual(["resp_bg"]);
      // The visible turn keeps streaming.
      expect(useChatStore.getState().activeResponse).toEqual({
        responseId: "resp_visible",
        state: "streaming",
        error: null,
      });
      expect(useChatStore.getState().interruptedResponseIds).toEqual([]);
    });

    it("still applies events delivered by the visible conversation's own stream", () => {
      // Routing must not make the normal path a no-op — a gate that dropped
      // everything would satisfy the "visible untouched" half of every case
      // above. This is the positive control for the foreground path.
      handleSessionEvent(
        { type: "session_status", conversationId: "conv_visible", status: "running" },
        "conv_visible",
      );
      expect(useChatStore.getState().sessionStatus).toBe("running");
    });

    it("drops an event whose conversation has been evicted", () => {
      // A late event for a conversation the registry has released must not
      // resurrect its state, and must not fall through onto the visible one.
      releaseConversation("conv_bg");
      useChatStore.setState({ sessionStatus: "idle" });
      handleSessionEvent(
        { type: "session_status", conversationId: "conv_bg", status: "running" },
        "conv_bg",
      );
      expect(useChatStore.getState().sessionStatus).toBe("idle");
    });
  });
});

describe("chatStore — handleSessionEvent (resource events)", () => {
  function makeTerminalResource(
    id: string,
    overrides?: { name?: string; sessionKey?: string; running?: boolean },
  ): Record<string, unknown> {
    return {
      id,
      object: "session.resource",
      type: "terminal",
      session_id: "conv_abc",
      name: `${overrides?.name ?? "bash"}:${overrides?.sessionKey ?? "s1"}`,
      environment: `env_${id}`,
      metadata: {
        terminal_name: overrides?.name ?? "bash",
        session_key: overrides?.sessionKey ?? "s1",
        running: overrides?.running ?? true,
      },
    };
  }

  describe("session.resource.created (terminal)", () => {
    it("appends a new terminal to the cached list", () => {
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), []);
      const event: SessionResourceCreatedEvent = {
        type: "session_resource_created",
        resource: makeTerminalResource("terminal_bash_s1") as never,
      };

      handleSessionEvent(event);

      const cached = client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"));
      expect(cached).toEqual([
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
      ]);
    });

    it("does not resurrect a shell the user closed while its create was in flight", () => {
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), []);
      setTerminalLaunching("terminal_bash_s1", "attach");
      try {
        expect(requestCloseDuringLaunch("terminal_bash_s1")).toBe(true);
        handleSessionEvent({
          type: "session_resource_created",
          resource: makeTerminalResource("terminal_bash_s1") as never,
        });
        expect(client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"))).toEqual([]);
      } finally {
        clearClosedDuringLaunch("terminal_bash_s1");
        setTerminalLaunching("terminal_bash_s1", null);
      }
    });

    it("is idempotent for duplicate resource ids", () => {
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), [
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
      ]);
      handleSessionEvent({
        type: "session_resource_created",
        resource: makeTerminalResource("terminal_bash_s1") as never,
      });
      const cached = client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"));
      expect(cached).toHaveLength(1);
    });

    it("initializes a cold cache so the count updates without a mounted hook", () => {
      // Cold cache (panel closed / hook not mounted yet). Snapshot-on-
      // connect provides the baseline over the stream, so we seed the
      // cache here rather than waiting for the response-end refetch —
      // this is what makes the terminal count update live.
      handleSessionEvent({
        type: "session_resource_created",
        resource: makeTerminalResource("terminal_bash_s1") as never,
      });
      const cached = client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"));
      expect(cached).toEqual([
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
      ]);
    });

    it("ignores non-terminal resource creations", () => {
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), []);
      handleSessionEvent({
        type: "session_resource_created",
        resource: {
          id: "file_abc",
          type: "file",
          name: "report.pdf",
          metadata: {},
        } as never,
      });
      const cached = client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"));
      expect(cached).toEqual([]);
    });
  });

  describe("session.resource.deleted (terminal)", () => {
    it("removes the matching terminal from the cached list", () => {
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), [
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
        { id: "terminal_python_s2", name: "python", session: "s2", running: true },
      ]);
      const event: SessionResourceDeletedEvent = {
        type: "session_resource_deleted",
        resourceId: "terminal_bash_s1",
        resourceType: "terminal",
        sessionId: "conv_abc",
      };

      handleSessionEvent(event);

      const cached = client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"));
      expect(cached).toEqual([
        { id: "terminal_python_s2", name: "python", session: "s2", running: true },
      ]);
    });

    it("is a no-op for an unknown resource id", () => {
      const initial: TerminalInfo[] = [
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
      ];
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), initial);
      handleSessionEvent({
        type: "session_resource_deleted",
        resourceId: "terminal_nope",
        resourceType: "terminal",
        sessionId: "conv_abc",
      });
      expect(client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"))).toEqual(initial);
    });

    it("ignores non-terminal resource deletions", () => {
      const initial: TerminalInfo[] = [
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
      ];
      client.setQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"), initial);
      handleSessionEvent({
        type: "session_resource_deleted",
        resourceId: "file_abc",
        resourceType: "file",
        sessionId: "conv_abc",
      });
      expect(client.getQueryData<TerminalInfo[]>(terminalsQueryKey("conv_abc"))).toEqual(initial);
    });
  });

  describe("session.child_session.updated", () => {
    const child = (overrides: Partial<ChildSessionInfo> = {}): Record<string, unknown> => ({
      id: "conv_child1",
      title: "researcher:auth",
      task_summary: null,
      tool: "researcher",
      session_name: "auth",
      current_task_status: "in_progress",
      busy: true,
      last_task_error: null,
      last_message_preview: "looking…",
      ...overrides,
    });

    it("upserts a new child into the cached list", () => {
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), []);
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: child(),
      });
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      expect(cached).toEqual([
        {
          id: "conv_child1",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          labels: {},
          current_task_status: "in_progress",
          last_task_error: null,
          busy: true,
          last_message_preview: "looking…",
          // Insert path defaults the count to 0 when the delta omits it.
          pending_elicitations_count: 0,
        },
      ]);
    });

    it("merges an existing child in place on a status change", () => {
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), [
        {
          id: "conv_child1",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ]);
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: child({ current_task_status: "completed", busy: false }),
      });
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      // Still one row (merged, not appended); busy flipped to false.
      expect(cached).toHaveLength(1);
      expect(cached?.[0].busy).toBe(false);
      expect(cached?.[0].current_task_status).toBe("completed");
    });

    it("merges a PARTIAL status delta without clobbering the preview", () => {
      // Runner status deltas omit last_message_preview; the merge must
      // keep the snapshot's preview rather than nulling it.
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), [
        {
          id: "conv_child1",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: "digging through auth.py",
          pending_elicitations_count: 0,
        },
      ]);
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        // Partial: only busy + status (what a runner status delta carries).
        child: { id: "conv_child1", busy: false, current_task_status: "completed" },
      });
      const row = client.getQueryData<ChildSessionInfo[]>(
        childSessionsQueryKey("conv_parent"),
      )?.[0];
      expect(row?.busy).toBe(false); // updated
      expect(row?.last_message_preview).toBe("digging through auth.py"); // preserved
      expect(row?.title).toBe("researcher:auth"); // preserved
    });

    it("merges a PARTIAL preview delta without clobbering busy/status", () => {
      // Runner preview deltas carry only last_message_preview; busy and
      // status from the prior status delta must survive.
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), [
        {
          id: "conv_child1",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ]);
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: { id: "conv_child1", last_message_preview: "found the bug" },
      });
      const row = client.getQueryData<ChildSessionInfo[]>(
        childSessionsQueryKey("conv_parent"),
      )?.[0];
      expect(row?.last_message_preview).toBe("found the bug"); // updated
      expect(row?.busy).toBe(true); // preserved
      expect(row?.current_task_status).toBe("in_progress"); // preserved
    });

    it("merges a failed status delta with a durable error", () => {
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), [
        {
          id: "conv_child1",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: "booting worker",
          pending_elicitations_count: 0,
        },
      ]);
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: {
          id: "conv_child1",
          busy: false,
          current_task_status: "failed",
          last_task_error: {
            code: "required_terminal_exited",
            message: "Required terminal exited unexpectedly",
          },
        },
      });
      const row = client.getQueryData<ChildSessionInfo[]>(
        childSessionsQueryKey("conv_parent"),
      )?.[0];
      expect(row?.busy).toBe(false);
      expect(row?.current_task_status).toBe("failed");
      expect(row?.last_task_error).toEqual({
        code: "required_terminal_exited",
        message: "Required terminal exited unexpectedly",
      });
    });

    it("clears a stale child error when the runner sends an active status", () => {
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), [
        {
          id: "conv_child1",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          busy: false,
          last_task_error: {
            code: "required_terminal_exited",
            message: "Required terminal exited unexpectedly",
          },
          last_message_preview: "boot failed",
          pending_elicitations_count: 0,
        },
      ]);
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: {
          id: "conv_child1",
          busy: true,
          current_task_status: "in_progress",
          last_task_error: null,
        },
      });
      const row = client.getQueryData<ChildSessionInfo[]>(
        childSessionsQueryKey("conv_parent"),
      )?.[0];
      expect(row?.busy).toBe(true);
      expect(row?.current_task_status).toBe("in_progress");
      expect(row?.last_task_error).toBeNull();
    });

    it("initializes a cold child-sessions cache from a full delta", () => {
      // Snapshot-on-connect / spawn deltas carry full rows, so a cold
      // cache is seeded (lets child status update without a mounted hook).
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: child(),
      });
      const cached = client.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"));
      expect(cached).toHaveLength(1);
      expect(cached?.[0].id).toBe("conv_child1");
      expect(cached?.[0].busy).toBe(true);
    });

    it("refetches the parent's child list when a child goes idle without a preview", () => {
      // claude-native turn-complete deltas carry busy=false but no preview
      // (the reply lives in the tmux pane). Refetch so the server-computed
      // preview lands instead of staying stale.
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), []);
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: { id: "conv_child1", busy: false },
      });
      expect(spy).toHaveBeenCalledWith({ queryKey: childSessionsQueryKey("conv_parent") });
    });

    it("does NOT refetch when the idle delta already carries a preview", () => {
      // In-process harnesses include the preview in the delta — the in-place
      // patch suffices, so no refetch is triggered.
      client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_parent"), []);
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_child_session_updated",
        conversationId: "conv_parent",
        childSessionId: "conv_child1",
        child: { id: "conv_child1", busy: false, last_message_preview: "done." },
      });
      expect(spy).not.toHaveBeenCalled();
    });
  });

  describe("session.changed_files.invalidated", () => {
    it("coalesces and invalidates filesystem query caches for the session", async () => {
      vi.useFakeTimers();
      const spy = vi.spyOn(client, "invalidateQueries");
      handleSessionEvent({
        type: "session_changed_files_invalidated",
        sessionId: "conv_abc",
        environmentId: "default",
      });
      handleSessionEvent({
        type: "session_changed_files_invalidated",
        sessionId: "conv_abc",
        environmentId: "default",
      });
      expect(spy).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(750);

      expect(spy).toHaveBeenCalledWith({
        queryKey: ["workspace-changed-files", "conv_abc"],
      });
      expect(spy).toHaveBeenCalledWith({
        queryKey: ["workspace-all-files", "conv_abc"],
      });
      expect(spy).toHaveBeenCalledWith({
        queryKey: ["workspace-dir", "conv_abc"],
        refetchType: "none",
      });
      expect(spy).toHaveBeenCalledWith({
        queryKey: ["workspace-dir-listing", "conv_abc"],
        refetchType: "none",
      });
      // Environment availability refetches too (default refetchType, so the
      // active AppShell query re-runs): the post-switch runner reset
      // publishes this event after closing the old agent's env, and this
      // invalidation is what flips the Files tab across an os_env-boundary
      // agent switch. Missing → the tab stays stale for the 60 s staleTime.
      expect(spy).toHaveBeenCalledWith({
        queryKey: ["workspace-environment", "conv_abc"],
      });
      // 5 = the four filesystem-view keys + workspace-environment, all from
      // ONE debounced flush (the two events above coalesced). 10 would mean
      // the debounce broke and each event flushed separately.
      expect(spy).toHaveBeenCalledTimes(5);
      spy.mockRestore();
    });
  });

  describe("session.terminal.activity", () => {
    it("records an activity pulse so the badge can light without an attach", () => {
      const before = useTerminalActivityStore.getState().lastActive["terminal_zsh_s1"];
      const t0 = Date.now();
      handleSessionEvent({
        type: "session_terminal_activity",
        sessionId: "conv_abc",
        terminalId: "terminal_zsh_s1",
      });
      const after = useTerminalActivityStore.getState().lastActive["terminal_zsh_s1"];
      // A fresh, CURRENT timestamp (>= the moment before dispatch) proves
      // the pulse landed now — not a stale value left from a prior test.
      // useTerminalStatuses reads this against ACTIVE_OUTPUT_WINDOW_MS
      // (1500ms) to decide "active", so an old timestamp wouldn't light.
      expect(typeof after).toBe("number");
      expect(after).not.toBe(before);
      expect(after as number).toBeGreaterThanOrEqual(t0);
    });
  });
});

describe("chatStore — submitApproval", () => {
  it("keeps Kiro pending, deduplicates clicks and ignores a late failed POST after receipt", async () => {
    bindConversationForTest("conv_kiro");
    useChatStore.setState({
      blocks: [
        {
          ...elicitationBlock("elic_kiro"),
          nativeDelivery: { state: "unconfirmed", attempt: "retry-1", action: "accept" },
        },
      ],
    });
    let finish!: (response: Response) => void;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    const submitting = useChatStore
      .getState()
      .submitApproval("elic_kiro", "accept", undefined, { native_delivery_attempt: "retry-1" });
    expect(useChatStore.getState().blocks[0]).toMatchObject({
      status: "pending",
      nativeDelivery: { state: "sending" },
    });
    await useChatStore.getState().submitApproval("elic_kiro", "accept");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    handleSessionEvent({ type: "elicitation_resolved", elicitationId: "elic_kiro" });
    finish(mockResponse({}, { ok: false, status: 500 }));
    await submitting;
    expect(useChatStore.getState().blocks[0]).toMatchObject({
      status: "responded",
      response: { action: "auto_resolved" },
    });
  });

  it("restores the current Kiro retry after a failed POST with no newer evidence", async () => {
    useChatStore.setState({
      conversationId: "conv_kiro",
      blocks: [
        {
          ...elicitationBlock("elic_kiro"),
          nativeDelivery: { state: "unconfirmed", attempt: "retry-1", action: "decline" },
        },
      ],
    });
    fetchMock.mockImplementationOnce(() => mockResponse({}, { ok: false, status: 500 }));
    await useChatStore
      .getState()
      .submitApproval("elic_kiro", "decline", undefined, { native_delivery_attempt: "retry-1" });
    expect(useChatStore.getState().blocks[0]).toMatchObject({
      status: "pending",
      nativeDelivery: { state: "unconfirmed", attempt: "retry-1", action: "decline" },
    });
  });

  it("keeps a verdict the server didn't take, with why, so its card can retry it", async () => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [elicitationBlock("elic_retry")] });

    fetchMock.mockImplementationOnce(() => Promise.reject(new TypeError("Failed to fetch")));
    await useChatStore.getState().submitApproval("elic_retry", "accept");
    expect(useChatStore.getState().blocks[0]).toMatchObject({
      status: "pending",
      response: null,
      sendFailure: { reason: "offline", action: "accept" },
    });

    fetchMock.mockImplementationOnce(() => mockResponse({}, { ok: false, status: 403 }));
    await useChatStore.getState().submitApproval("elic_retry", "decline");
    expect(useChatStore.getState().blocks[0]).toMatchObject({
      status: "pending",
      sendFailure: { reason: "forbidden", action: "decline" },
    });
  });

  it("keeps an AskUserQuestion draft until the server accepts the verdict", async () => {
    useChatStore.setState({ conversationId: "conv_abc", blocks: [elicitationBlock("elic_ask")] });
    saveRegionDraft("elic_ask");

    fetchMock.mockImplementationOnce(() => mockResponse({}, { ok: false, status: 500 }));
    await useChatStore
      .getState()
      .submitApproval("elic_ask", "accept", { "Pick a region": "eu-west" });
    expect(useChatStore.getState().blocks[0]).toMatchObject({ status: "pending" });
    expect(getAskUserQuestionDraft("elic_ask", regionSignature)?.customInputs).toEqual({
      "Pick a region": "eu-west",
    });

    await useChatStore
      .getState()
      .submitApproval("elic_ask", "accept", { "Pick a region": "eu-west" });
    expect(getAskUserQuestionDraft("elic_ask", regionSignature)).toBeUndefined();
  });

  it("keeps a competing answer pending and refreshes its snapshot without clearing the draft", async () => {
    const sid = "conv_answer_race";
    const eid = "elic_answer_race";
    seedSession(sid, []);
    seedPendingElicitations(sid, [
      {
        type: "response.elicitation_request",
        elicitation_id: eid,
        params: {
          mode: "form",
          message: "Choose a region",
          requestedSchema: {},
          phase: "tool_call",
        },
      },
    ]);
    await useChatStore.getState().switchTo(sid);
    saveRegionDraft(eid);
    const snapshots: string[] = [];
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith(`/elicitations/${eid}/resolve`)) {
        return mockResponse(
          { error: { code: "parent_answer_in_flight", retryable: true } },
          { ok: false, status: 409 },
        );
      }
      if (url.includes(`/v1/sessions/${sid}?`) && init?.method !== "POST") snapshots.push(url);
      return defaultFetchHandler(input, init);
    });
    toast.dismiss();
    const view = render(createElement(Toaster));
    onTestFinished(() => {
      view.unmount();
      toast.dismiss();
    });
    await useChatStore.getState().submitApproval(eid, "accept");
    expect(
      useChatStore
        .getState()
        .blocks.find((b) => b.type === "elicitation" && b.elicitationId === eid),
    ).toMatchObject({ status: "pending", response: null });
    expect(getLocalElicitationResolutions().answeredElicitationIds.has(eid)).toBe(false);
    expect(getAskUserQuestionDraft(eid, regionSignature)?.customInputs).toEqual({
      "Pick a region": "eu-west",
    });
    expect(snapshots.some((url) => url.includes("include_items=false"))).toBe(true);
    expect(
      await screen.findByText(
        "Another answer to this prompt is being delivered. Reload if it's still pending.",
      ),
    ).toBeInTheDocument();
  });

  it("posts the verdict to the elicitation resolve URL and optimistically marks responded", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [elicitationBlock("elic_xyz")],
    });

    await useChatStore.getState().submitApproval("elic_xyz", "accept");

    // URL-based elicitation: verdict goes to the dedicated resolve
    // URL (elicitation id in the path), with the bare MCP body.
    const events = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_abc/elicitations/elic_xyz/resolve"),
    );
    expect(events).toHaveLength(1);
    const body = JSON.parse((events[0]![1] as RequestInit).body as string);
    expect(body).toEqual({ action: "accept" });

    const block = useChatStore.getState().blocks[0];
    if (block?.type === "elicitation") {
      expect(block.status).toBe("responded");
      expect(block.response).toEqual({ action: "accept" });
    }
  });

  it("preserves Codex MCP persistence metadata in the resolve payload", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [elicitationBlock("elic_codex_mcp")],
    });

    await useChatStore
      .getState()
      .submitApproval("elic_codex_mcp", "accept", undefined, { persist: "session" });

    const events = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_abc/elicitations/elic_codex_mcp/resolve"),
    );
    expect(events).toHaveLength(1);
    const body = JSON.parse((events[0]![1] as RequestInit).body as string);
    expect(body).toEqual({ action: "accept", _meta: { persist: "session" } });

    const block = useChatStore.getState().blocks[0];
    expect(block?.type).toBe("elicitation");
    if (!block || block.type !== "elicitation") {
      throw new Error("expected submitApproval to preserve the elicitation block");
    }
    expect(block.response).toEqual({ action: "accept", _meta: { persist: "session" } });
  });

  it("preserves Codex execpolicy amendment content when submitting approval", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [elicitationBlock("elic_cmd")],
    });

    const amendment = [".venv/bin/python", "-m", "pytest"];
    await useChatStore.getState().submitApproval("elic_cmd", "accept", {
      execpolicy_amendment: amendment,
    });

    const events = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_abc/elicitations/elic_cmd/resolve"),
    );
    expect(events).toHaveLength(1);
    const body = JSON.parse((events[0]![1] as RequestInit).body as string);
    expect(body).toEqual({
      action: "accept",
      content: { execpolicy_amendment: amendment },
    });

    const block = useChatStore.getState().blocks[0];
    expect(block?.type).toBe("elicitation");
    if (!block || block.type !== "elicitation") {
      throw new Error("expected submitApproval to preserve the elicitation block");
    }
    expect(block.status).toBe("responded");
    expect(block.response).toEqual({
      action: "accept",
      content: { execpolicy_amendment: amendment },
    });
  });

  it("posts mirrored child elicitation verdicts to the child session resolve URL", async () => {
    useChatStore.setState({
      conversationId: "conv_parent",
      blocks: [{ ...elicitationBlock("elic_child"), targetSessionId: "conv_child" }],
    });

    await useChatStore.getState().submitApproval("elic_child", "accept");

    const childCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_child/elicitations/elic_child/resolve"),
    );
    const parentCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_parent/elicitations/elic_child/resolve"),
    );
    expect(childCalls).toHaveLength(1);
    expect(parentCalls).toHaveLength(0);
    const body = JSON.parse((childCalls[0]![1] as RequestInit).body as string);
    expect(body).toEqual({ action: "accept" });
  });

  it("targets the passed conversation (side chat), not the active one", async () => {
    // A side-chat approval card passes its child id. The elicitation lives in
    // the CHILD's entry, not the active conversation's — resolve it there, and
    // leave the active (main) conversation untouched.
    const child = bindConversationForTest("conv_side_x", {
      blocks: [elicitationBlock("elic_side")],
    });
    // Bind the parent LAST so it is the active conversation with no matching
    // block; the child stays a background registry entry.
    bindConversationForTest("conv_parent_x", { blocks: [] });

    await useChatStore
      .getState()
      .submitApproval("elic_side", "accept", undefined, undefined, "conv_side_x");

    const childCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_side_x/elicitations/elic_side/resolve"),
    );
    const parentCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_parent_x/elicitations/elic_side/resolve"),
    );
    expect(childCalls).toHaveLength(1);
    expect(parentCalls).toHaveLength(0);

    // The child's block flipped; the active parent is untouched.
    const childBlock = child.get().blocks[0];
    expect(childBlock?.type === "elicitation" && childBlock.status).toBe("responded");
    expect(useChatStore.getState().blocks).toHaveLength(0);
  });

  it("re-reads the answered session and its ancestors once the server acknowledges the answer", async () => {
    const refresh = vi
      .spyOn(answeredSessionRefresh, "refreshAnsweredSessions")
      .mockResolvedValue(undefined);
    onTestFinished(() => refresh.mockRestore());
    client.setQueryData(["session", "conv_child"], {
      id: "conv_child",
      parentSessionId: "conv_parent",
    });
    useChatStore.setState({
      conversationId: "conv_child",
      blocks: [elicitationBlock("elic_child_answer")],
    });

    await useChatStore.getState().submitApproval("elic_child_answer", "accept");

    expect(refresh).toHaveBeenCalledWith(client, ["conv_child", "conv_parent"]);
  });

  it("leaves the sessions as they are when the answer is not acknowledged", async () => {
    const refresh = vi
      .spyOn(answeredSessionRefresh, "refreshAnsweredSessions")
      .mockResolvedValue(undefined);
    onTestFinished(() => refresh.mockRestore());
    useChatStore.setState({
      conversationId: "conv_unsent",
      blocks: [elicitationBlock("elic_unsent")],
    });
    fetchMock.mockImplementationOnce(() => mockResponse({}, { ok: false, status: 500 }));

    await useChatStore.getState().submitApproval("elic_unsent", "accept");

    expect(refresh).not.toHaveBeenCalled();
  });

  it("rolls back to 'pending' when the network call fails", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [elicitationBlock("elic_xyz")],
    });
    fetchMock.mockImplementationOnce(() => mockResponse({}, { ok: false, status: 500 }));

    await useChatStore.getState().submitApproval("elic_xyz", "accept");

    const block = useChatStore.getState().blocks[0];
    if (block?.type === "elicitation") {
      expect(block.status).toBe("pending");
      expect(block.response).toBeNull();
    }
    expect(getLocalElicitationResolutions().answeredElicitationIds.has("elic_xyz")).toBe(false);
  });

  it("rolls back on the answering conversation when the failure outlives a switch", async () => {
    // The approve POST can outlive a switch away. Resolving the rollback target
    // late reopened the card on whatever conversation was then visible while
    // leaving the answering one wrongly marked responded — so the user's failed
    // approval silently disappeared and a stranger's card sprouted buttons.
    seedSession("conv_approve", []);
    seedSession("conv_after", []);
    let failResolve: (() => void) | null = null;
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_approve/elicitations/elic_late/resolve")) {
        return new Promise<Response>((resolve) => {
          failResolve = () => resolve(mockResponse({}, { ok: false, status: 500 }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_approve");
    conversationRegistry.peek("conv_approve")!.setState({
      blocks: [elicitationBlock("elic_late")],
    });
    const approving = useChatStore.getState().submitApproval("elic_late", "accept");
    await tick();

    await useChatStore.getState().switchTo("conv_after");
    failResolve!();
    await approving;

    // The card is answerable again on the conversation that owns it.
    const card = conversationRegistry.peek("conv_approve")!.getState().blocks[0];
    expect(card?.type).toBe("elicitation");
    if (card?.type !== "elicitation") throw new Error("expected an elicitation block");
    expect(card.status).toBe("pending");
    expect(card.response).toBeNull();
    // The visible conversation gained nothing.
    expect(useChatStore.getState().blocks).toEqual([]);
  });

  it("only updates the matching elicitation by id (other pending blocks untouched)", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [elicitationBlock("elic_a"), elicitationBlock("elic_b")],
    });

    await useChatStore.getState().submitApproval("elic_b", "decline");

    const blocks = useChatStore.getState().blocks;
    if (blocks[0]?.type === "elicitation") expect(blocks[0].status).toBe("pending");
    if (blocks[1]?.type === "elicitation") {
      expect(blocks[1].status).toBe("responded");
      expect(blocks[1].response).toEqual({ action: "decline" });
    }
  });

  it("no-op when no session is bound", async () => {
    useChatStore.setState({
      conversationId: null,
      blocks: [elicitationBlock("elic_xyz")],
    });

    await useChatStore.getState().submitApproval("elic_xyz", "accept");

    expect(fetchMock).not.toHaveBeenCalled();
    const block = useChatStore.getState().blocks[0];
    if (block?.type === "elicitation") expect(block.status).toBe("pending");
  });
});

describe("chatStore — tool_result does not resolve elicitations", () => {
  function toolResultEvent(callId: string): StreamEvent {
    return {
      type: "tool_result",
      callId,
      output: "ok",
      itemId: `fco_${callId}`,
      responseId: "resp_1",
    };
  }

  function toolCallEvent(callId: string): StreamEvent {
    return {
      type: "tool_call",
      name: "AskUserQuestion",
      arguments: { questions: [] },
      callId,
      status: "completed",
      agentName: "claude-native-ui",
      itemId: `fc_${callId}`,
      responseId: "resp_1",
    };
  }

  it("leaves pending cards untouched on tool_result", () => {
    // A tool result has no elicitation id, so it cannot prove which
    // prompt was answered. Resolving by position regresses Codex
    // sessions with multiple simultaneous prompts: approving one
    // prompt makes its tool result arrive while the other prompt is
    // still genuinely pending.
    useChatStore.setState({
      blocks: [elicitationBlock("elic_older"), elicitationBlock("elic_newer")],
    });

    handleSessionEvent(toolResultEvent("call_xyz"));

    const blocks = useChatStore.getState().blocks;
    const older = blocks.find((b) => b.type === "elicitation" && b.elicitationId === "elic_older");
    const newer = blocks.find((b) => b.type === "elicitation" && b.elicitationId === "elic_newer");
    if (older?.type !== "elicitation" || newer?.type !== "elicitation") {
      throw new Error("expected both elicitation blocks to be present");
    }
    expect(older.status).toBe("pending");
    expect(older.response).toBeNull();
    expect(newer.status).toBe("pending");
    expect(newer.response).toBeNull();
  });

  it("does not mark another pending card resolved after one approval's tool_result", async () => {
    // Regression for Codex app-server elicitations: request A and
    // request B can be visible together. After approving A, the
    // result for A must not flip B to "Resolved elsewhere"; B is
    // still waiting for its own user verdict.
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [elicitationBlock("elic_a"), elicitationBlock("elic_b")],
    });

    await useChatStore.getState().submitApproval("elic_a", "accept");
    handleSessionEvent(toolResultEvent("call_for_a"));

    const blocks = useChatStore.getState().blocks;
    const approved = blocks.find((b) => b.type === "elicitation" && b.elicitationId === "elic_a");
    const pending = blocks.find((b) => b.type === "elicitation" && b.elicitationId === "elic_b");
    if (approved?.type !== "elicitation" || pending?.type !== "elicitation") {
      throw new Error("expected both elicitation blocks to be present");
    }
    expect(approved.status).toBe("responded");
    expect(approved.response).toEqual({ action: "accept" });
    expect(pending.status).toBe("pending");
    expect(pending.response).toBeNull();
  });

  it("does NOT clear on tool_call (function_call)", () => {
    // Claude sometimes emits the function_call item BEFORE the
    // user finishes interacting with the tool's TUI prompt
    // (notably AskUserQuestion). Clearing on function_call would
    // prematurely close the card while the picker is still open,
    // and it also carries no elicitation id.
    useChatStore.setState({ blocks: [elicitationBlock("elic_live")] });

    handleSessionEvent(toolCallEvent("call_pending"));

    const block = useChatStore.getState().blocks[0];
    if (block?.type !== "elicitation") {
      throw new Error("expected an elicitation block");
    }
    expect(block.status).toBe("pending");
    expect(block.response).toBeNull();
  });

  it("leaves already-responded cards alone", () => {
    // The user already approved this elicitation via the UI; its
    // response was recorded. A later tool_result must not
    // overwrite the recorded verdict with an auto_resolved
    // synthetic, or the approval history becomes misleading.
    const base = elicitationBlock("elic_already_done");
    if (base.type !== "elicitation") throw new Error("expected elicitation");
    const answered: AnyBlock = {
      ...base,
      status: "responded",
      response: { action: "accept" },
    };
    useChatStore.setState({ blocks: [answered] });

    handleSessionEvent(toolResultEvent("any_call_id"));

    const blocks = useChatStore.getState().blocks;
    const block = blocks[0];
    if (block?.type !== "elicitation") {
      throw new Error("expected an elicitation block");
    }
    expect(block.status).toBe("responded");
    expect(block.response).toEqual({ action: "accept" });
  });

  it("no-op when there are no elicitation blocks to clear", () => {
    // Streams without any approval surface must not crash on
    // tool_result — most tool results in the wild don't have an
    // approval surface behind them.
    useChatStore.setState({ blocks: [] });
    handleSessionEvent(toolResultEvent("call_any"));
    expect(useChatStore.getState().blocks).toEqual([]);
  });
});

describe("chatStore — elicitation_resolved", () => {
  // These cases call `handleSessionEvent` directly, with no stream to name the
  // delivering conversation. Bind one so the write has an entry to land on,
  // exactly as it would in production (`elicitation_resolved` carries no
  // conversation id, so it is routed by its delivering stream).
  beforeEach(() => {
    bindConversationForTest("conv_elic");
  });

  function elicitationResolvedEvent(
    id: string,
    action?: "accept" | "decline" | "cancel",
    reason?: "unanswered",
  ): StreamEvent {
    return {
      type: "elicitation_resolved",
      elicitationId: id,
      ...(action ? { action } : {}),
      ...(reason ? { reason } : {}),
    };
  }

  it("flips the matching card to auto_resolved by elicitation_id", () => {
    // The server emits this event when an approval is cleared via
    // any path (second tab, REPL TUI, PermissionRequest hook's
    // tool-result auto-resolve). Match by id, not first-pending —
    // that's the whole reason for the explicit signal. If the
    // handler reverts to a heuristic scan, this regresses to the
    // wrong-card behaviour the new event was added to fix.
    useChatStore.setState({
      blocks: [elicitationBlock("elic_older"), elicitationBlock("elic_target")],
    });

    handleSessionEvent(elicitationResolvedEvent("elic_target"));

    const blocks = useChatStore.getState().blocks;
    const older = blocks.find((b) => b.type === "elicitation" && b.elicitationId === "elic_older");
    const target = blocks.find(
      (b) => b.type === "elicitation" && b.elicitationId === "elic_target",
    );
    if (older?.type !== "elicitation" || target?.type !== "elicitation") {
      throw new Error("expected both elicitation blocks to be present");
    }
    // Older stays pending — only the matched id flips.
    expect(older.status).toBe("pending");
    expect(older.response).toBeNull();
    expect(target.status).toBe("responded");
    expect(target.response).toEqual({ action: "auto_resolved" });
  });

  it("carries a delivered verdict to the card instead of the neutral pill", () => {
    // An approval answered on ANOTHER surface (native terminal popup,
    // second tab, approve page) resolves with a real verdict, and the
    // server publishes it on the event. The card must show that verdict —
    // hardcoding auto_resolved rendered every such approval as the
    // ambiguous "Resolved elsewhere" pill, so the user could not tell
    // whether the tool was approved and the session looked stuck.
    useChatStore.setState({ blocks: [elicitationBlock("elic_verdict")] });
    saveRegionDraft("elic_verdict");

    handleSessionEvent(elicitationResolvedEvent("elic_verdict", "accept"));

    const block = useChatStore.getState().blocks[0];
    if (block?.type !== "elicitation") {
      throw new Error("expected an elicitation block");
    }
    expect(block.status).toBe("responded");
    expect(block.response).toEqual({ action: "accept" });
    expect(getAskUserQuestionDraft("elic_verdict", regionSignature)).toBeUndefined();
  });

  it("carries the unanswered reason so the card can say the prompt expired", () => {
    // The deferred clear after a hook stopped waiting carries no verdict
    // but does say why. Keeping the reason on the neutral pill lets the
    // card tell the user the prompt expired and how to resume, instead
    // of implying someone resolved it elsewhere.
    useChatStore.setState({ blocks: [elicitationBlock("elic_expired")] });

    handleSessionEvent(elicitationResolvedEvent("elic_expired", undefined, "unanswered"));

    const block = useChatStore.getState().blocks[0];
    if (block?.type !== "elicitation") {
      throw new Error("expected an elicitation block");
    }
    expect(block.status).toBe("responded");
    expect(block.response).toEqual({ action: "auto_resolved", reason: "unanswered" });
  });

  it("leaves already-responded cards alone", () => {
    // A duplicate elicitation_resolved (e.g. the server's
    // approval-dispatch published one, and the hook's finally
    // also fired one for the same id) must not overwrite the
    // recorded verdict. Otherwise the user's "Approved" /
    // "Selected: X" pill would silently flip to "Resolved
    // elsewhere" — losing the action and selections.
    const base = elicitationBlock("elic_done");
    if (base.type !== "elicitation") throw new Error("expected elicitation");
    const answered: AnyBlock = {
      ...base,
      status: "responded",
      response: { action: "accept", content: { answer: "yes" } },
    };
    useChatStore.setState({ blocks: [answered] });

    handleSessionEvent(elicitationResolvedEvent("elic_done"));

    const block = useChatStore.getState().blocks[0];
    if (block?.type !== "elicitation") {
      throw new Error("expected an elicitation block");
    }
    expect(block.status).toBe("responded");
    expect(block.response).toEqual({ action: "accept", content: { answer: "yes" } });
  });

  it("is a no-op when no card matches the id", () => {
    // A late-arriving event for an elicitation the client never
    // saw (e.g. dropped during a brief SSE disconnect that
    // reconnected after the request was already resolved) is
    // discarded silently. The chat-store stays untouched.
    useChatStore.setState({ blocks: [elicitationBlock("elic_a")] });
    handleSessionEvent(elicitationResolvedEvent("elic_unknown"));
    const block = useChatStore.getState().blocks[0];
    if (block?.type !== "elicitation") {
      throw new Error("expected an elicitation block");
    }
    expect(block.status).toBe("pending");
    expect(block.response).toBeNull();
  });

  it("no-op when there are no elicitation blocks at all", () => {
    // The handler must not crash on streams with no approval
    // surface — the server publishes the event unconditionally
    // on every approval clear, even when no SSE subscriber has
    // an open chat for the session.
    useChatStore.setState({ blocks: [] });
    handleSessionEvent(elicitationResolvedEvent("elic_x"));
    expect(useChatStore.getState().blocks).toEqual([]);
  });
});

// Binding projects persisted session state only. Opening a session must never
// mutate it or import configuration from another conversation.
describe("chatStore — session configuration scope", () => {
  const CLAUDE_MODEL_OPTIONS = [
    {
      id: "opus",
      model: "system.ai.claude-opus-4-10",
      displayName: "Opus 4.10",
      isDefault: true,
    },
    {
      id: "sonnet",
      model: "system.ai.claude-sonnet-5",
      displayName: "Sonnet 5",
      isDefault: false,
    },
  ];

  // Both events and cache states, each mute direction and outcome once.
  it.each([
    { event: "session_agent_changed", muted: true, success: true, cached: false },
    { event: "session_agent_changed", muted: false, success: false, cached: true },
    { event: "session_model_options", muted: false, success: true, cached: false },
    { event: "session_model_options", muted: true, success: false, cached: true },
  ])(
    "applies $event after mute=$muted settles with success=$success, cached=$cached",
    async ({ event, muted, success, cached }) => {
      const id = "conv_mute_refresh";
      seedSession(id);
      sessionLabels.set(id, muted ? {} : { [MUTED_LABEL_KEY]: "1" });
      await useChatStore.getState().switchTo(id);
      client.setQueryData(["conversation-backfill", id], {
        id,
        object: "conversation",
        title: "Mute refresh",
        created_at: 0,
        updated_at: 0,
        permission_level: null,
        labels: sessionLabels.get(id) ?? {},
      } satisfies Conversation);
      if (!cached) client.removeQueries({ queryKey: ["session", id], exact: true });
      expect(useChatStore.getState().codexModelOptions).toEqual([]);
      expect(useChatStore.getState().isNativeTerminalSession).toBe(false);
      let resolveSnapshot!: (response: Response) => void;
      const snapshotRead = vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            resolveSnapshot = resolve;
          }),
      );
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).split("?")[0] === `/v1/sessions/${id}`) {
          if (init?.method === "PATCH")
            return mockResponse(
              { labels: muted ? { [MUTED_LABEL_KEY]: "1" } : {} },
              { ok: success, status: success ? 200 : 500 },
            );
          return snapshotRead();
        }
        return defaultFetchHandler(input, init);
      });
      handleSessionEvent(
        event === "session_agent_changed"
          ? {
              type: "session_agent_changed",
              conversationId: id,
              agentId: "ag_updated",
              agentName: "Updated agent",
            }
          : { type: "session_model_options", conversationId: id },
      );
      await vi.waitFor(() => expect(snapshotRead).toHaveBeenCalledOnce());
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client }, children);
      const { result, unmount } = renderHook(() => useSetConversationMuted(), { wrapper });
      onTestFinished(() => {
        unmount();
        clearSessionMuteState();
        client.clear();
      });
      await act(async () => {
        await result.current.mutateAsync({ id, muted }).catch(() => {});
      });
      await waitFor(() => expect(result.current.status).toBe(success ? "success" : "error"));
      expect(snapshotRead).toHaveBeenCalledOnce();
      expect(client.getQueryState(["session", id])?.fetchStatus).toBe("fetching");
      resolveSnapshot(
        mockResponse({
          id,
          agent_id: "ag_updated",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { ...sessionLabels.get(id), "omnigent.wrapper": "claude-code-native-ui" },
          model_options: CLAUDE_MODEL_OPTIONS,
        }),
      );
      await vi.waitFor(() =>
        expect(useChatStore.getState().codexModelOptions).toEqual(CLAUDE_MODEL_OPTIONS),
      );
      if (event === "session_agent_changed") {
        expect(useChatStore.getState().isNativeTerminalSession).toBe(true);
        expect(useChatStore.getState().boundAgentId).toBe("ag_updated");
      }
      expect(
        !!client.getQueryData<{ labels: Record<string, string> }>(["session", id])?.labels[
          MUTED_LABEL_KEY
        ],
      ).toBe(success ? muted : !muted);
    },
  );

  interface SnapshotOverrides {
    labels?: Record<string, string>;
    reasoning_effort?: string | null;
    model_override?: string | null;
    cost_control_mode_override?: "on" | "off" | null;
    parent_session_id?: string | null;
    model_options?: Record<string, unknown>[];
  }

  /** Override the snapshot GET so a test can inject labels + overrides. */
  function withSnapshot(id: string, overrides: SnapshotOverrides): void {
    sessionLabels.set(id, { ...(overrides.labels ?? {}) });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.split("?")[0] === `/v1/sessions/${id}` && (init?.method ?? "GET") === "GET") {
        return mockResponse({
          id,
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: overrides.labels ?? {},
          reasoning_effort: overrides.reasoning_effort ?? null,
          model_override: overrides.model_override ?? null,
          cost_control_mode_override: overrides.cost_control_mode_override ?? null,
          parent_session_id: overrides.parent_session_id ?? null,
          model_options: overrides.model_options ?? [],
        });
      }
      return defaultFetchHandler(input, init);
    });
  }

  function patchCallsFor(id: string): Record<string, unknown>[] {
    return fetchMock.mock.calls
      .filter(([u, init]) => {
        const url = typeof u === "string" ? u : u.toString();
        return (
          url === `/v1/sessions/${id}` && (init as RequestInit | undefined)?.method === "PATCH"
        );
      })
      .map(([, init]) => {
        const body = (init as RequestInit | undefined)?.body;
        return body ? (JSON.parse(body as string) as Record<string, unknown>) : {};
      });
  }

  it("binds an empty native session without PATCHing or retaining prior configuration", async () => {
    seedSession("conv_cn", []);
    withSnapshot("conv_cn", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      model_options: CLAUDE_MODEL_OPTIONS,
    });

    useChatStore.setState({
      sessionReasoningEffort: "high",
      sessionModelOverride: "opus",
    });
    await useChatStore.getState().switchTo("conv_cn");

    const patches = patchCallsFor("conv_cn");
    expect(patches.some((p) => "reasoning_effort" in p)).toBe(false);
    expect(patches.some((p) => "model_override" in p)).toBe(false);

    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBeNull();
    expect(state.sessionReasoningEffort).toBeNull();
  });

  it("keeps in-session model changes out of create-composer preferences", async () => {
    window.localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { model: "haiku", effort: "low" } }),
    );
    seedSession("conv_pick_a", []);
    seedSession("conv_pick_b", []);
    let releaseA: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_pick_a" && init?.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          releaseA = () =>
            resolve(
              mockResponse({
                id: "conv_pick_a",
                agent_id: "agent_xyz",
                status: "idle",
                created_at: 0,
                items: [],
                model_override: "sonnet",
              }),
            );
        });
      }
      if (url === "/v1/sessions/conv_pick_b" && init?.method === "PATCH") {
        return mockResponse({
          id: "conv_pick_b",
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          model_override: "opus",
        });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_pick_a");
    const pickA = useChatStore.getState().setModel("sonnet");
    await tick();

    // Switch to B and pick a NEWER model, which settles first.
    await useChatStore.getState().switchTo("conv_pick_b");
    await useChatStore.getState().setModel("opus");
    expect(window.localStorage.getItem("omnigent.picker.model")).toBeNull();

    // A's slower PATCH now resolves last. Each result belongs to its own session.
    releaseA!();
    await pickA;

    expect(
      JSON.parse(window.localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}"),
    ).toEqual({ "claude-native": { model: "haiku", effort: "low" } });
    expect(useChatStore.getState().sessionModelOverride).toBe("opus");
    // A's own session override still settled to its canonical value.
    expect(conversationRegistry.peek("conv_pick_a")!.getState().sessionModelOverride).toBe(
      "sonnet",
    );
  });

  it("does not move the visible session when a bind lands after a switch away", async () => {
    seedSession("conv_slow_bind", []);
    seedSession("conv_now_visible", []);
    let releaseSnapshot: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (
        url.split("?")[0] === "/v1/sessions/conv_slow_bind" &&
        (init?.method ?? "GET") === "GET" &&
        releaseSnapshot === null
      ) {
        return new Promise<Response>((resolve) => {
          releaseSnapshot = () =>
            resolve(
              mockResponse({
                id: "conv_slow_bind",
                agent_id: "agent_xyz",
                status: "idle",
                created_at: 0,
                items: [],
                labels: { "omnigent.wrapper": "claude-code-native-ui" },
                // The snapshot would hand "sonnet" to the picker.
                model_override: "sonnet",
                reasoning_effort: "low",
                model_options: CLAUDE_MODEL_OPTIONS,
              }),
            );
        });
      }
      return defaultFetchHandler(input, init);
    });

    const binding = useChatStore.getState().switchTo("conv_slow_bind");
    await tick();
    // The user switches away before the snapshot lands.
    await useChatStore.getState().switchTo("conv_now_visible");
    releaseSnapshot!();
    await binding;

    // The visible conversation keeps its own empty snapshot...
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
    expect(useChatStore.getState().sessionReasoningEffort).toBeNull();
    // ...while the backgrounded conversation still hydrated its own state.
    expect(conversationRegistry.peek("conv_slow_bind")!.getState().sessionModelOverride).toBe(
      "sonnet",
    );
  });

  it("keeps the sticky as a preference when delayed model options arrive", async () => {
    seedSession("conv_cn_delayed", []);
    window.localStorage.setItem("omnigent.picker.model", "opus");
    let snapshotCount = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (
        url.split("?")[0] === "/v1/sessions/conv_cn_delayed" &&
        (init?.method ?? "GET") === "GET"
      ) {
        snapshotCount += 1;
        return mockResponse({
          id: "conv_cn_delayed",
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          model_override: null,
          model_options: snapshotCount === 1 ? [] : CLAUDE_MODEL_OPTIONS,
        });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "opus" });
    await useChatStore.getState().switchTo("conv_cn_delayed");

    expect(patchCallsFor("conv_cn_delayed").some((p) => "model_override" in p)).toBe(false);

    handleSessionEvent({
      type: "session_model_options",
      conversationId: "conv_cn_delayed",
    });
    await tick();

    // The catalog fills the picker; the sticky stays a preference — no
    // silent request is ever written on its behalf.
    expect(patchCallsFor("conv_cn_delayed").some((p) => "model_override" in p)).toBe(false);
    expect(useChatStore.getState()).toMatchObject({
      sessionModelOverride: null,
      codexModelOptions: CLAUDE_MODEL_OPTIONS,
    });
    window.localStorage.removeItem("omnigent.picker.model");
  });

  it("refetches a resolved Claude catalog when its event races the bind snapshot", async () => {
    seedSession("conv_cn_race", []);
    window.localStorage.setItem("omnigent.picker.model", "opus");
    let resolveInitialSnapshot: ((response: Response) => void) | null = null;
    let resolveItems: ((response: Response) => void) | null = null;
    let snapshotCount = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/v1/sessions/conv_cn_race/items")) {
        const response = defaultFetchHandler(input, init);
        return new Promise<Response>((resolve) => {
          resolveItems = resolve;
        }).then(() => response);
      }
      if (url.split("?")[0] === "/v1/sessions/conv_cn_race" && (init?.method ?? "GET") === "GET") {
        snapshotCount += 1;
        const response = mockResponse({
          id: "conv_cn_race",
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          model_override: null,
          model_options: snapshotCount === 1 ? [] : CLAUDE_MODEL_OPTIONS,
        });
        if (snapshotCount === 1) {
          return new Promise<Response>((resolve) => {
            resolveInitialSnapshot = resolve;
          });
        }
        return response;
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "opus" });
    const switchPromise = useChatStore.getState().switchTo("conv_cn_race");
    await tick();
    expect(resolveInitialSnapshot).not.toBeNull();

    handleSessionEvent({
      type: "session_model_options",
      conversationId: "conv_cn_race",
    });
    resolveInitialSnapshot!(
      mockResponse({
        id: "conv_cn_race",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        items: [],
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
        model_override: null,
        model_options: [],
      }),
    );
    await tick();
    expect(snapshotCount).toBe(2);
    resolveItems!(mockResponse({}));
    await switchPromise;
    await tick();

    // The raced catalog still lands; the sticky stays a preference and no
    // silent request is written.
    expect(patchCallsFor("conv_cn_race").some((p) => "model_override" in p)).toBe(false);
    expect(useChatStore.getState()).toMatchObject({
      sessionModelOverride: null,
      codexModelOptions: CLAUDE_MODEL_OPTIONS,
    });
    window.localStorage.removeItem("omnigent.picker.model");
  });

  it("keeps a catalog-absent sticky as a preference when the catalog wins the race", async () => {
    // Same race as above, but the sticky pick ("fable") is absent from the
    // raced catalog. Display never derives from the sticky, so nothing needs
    // clearing — the preference survives and no request is written.
    seedSession("conv_cn_race_removed", []);
    window.localStorage.setItem("omnigent.picker.model", "fable");
    let resolveInitialSnapshot: ((response: Response) => void) | null = null;
    let resolveItems: ((response: Response) => void) | null = null;
    let snapshotCount = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/v1/sessions/conv_cn_race_removed/items")) {
        const response = defaultFetchHandler(input, init);
        return new Promise<Response>((resolve) => {
          resolveItems = resolve;
        }).then(() => response);
      }
      if (
        url.split("?")[0] === "/v1/sessions/conv_cn_race_removed" &&
        (init?.method ?? "GET") === "GET"
      ) {
        snapshotCount += 1;
        const response = mockResponse({
          id: "conv_cn_race_removed",
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          model_override: null,
          model_options: snapshotCount === 1 ? [] : CLAUDE_MODEL_OPTIONS,
        });
        if (snapshotCount === 1) {
          return new Promise<Response>((resolve) => {
            resolveInitialSnapshot = resolve;
          });
        }
        return response;
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "fable" });
    const switchPromise = useChatStore.getState().switchTo("conv_cn_race_removed");
    await tick();
    expect(resolveInitialSnapshot).not.toBeNull();

    handleSessionEvent({
      type: "session_model_options",
      conversationId: "conv_cn_race_removed",
    });
    resolveInitialSnapshot!(
      mockResponse({
        id: "conv_cn_race_removed",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        items: [],
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
        model_override: null,
        model_options: [],
      }),
    );
    await tick();
    resolveItems!(mockResponse({}));
    await switchPromise;
    await tick();

    expect(patchCallsFor("conv_cn_race_removed").some((patch) => "model_override" in patch)).toBe(
      false,
    );
    expect(useChatStore.getState()).toMatchObject({
      sessionModelOverride: null,
      codexModelOptions: CLAUDE_MODEL_OPTIONS,
    });
    window.localStorage.removeItem("omnigent.picker.model");
  });

  it("does not apply a persisted Claude alias removed from the delayed catalog", async () => {
    seedSession("conv_cn_delayed_removed", []);
    window.localStorage.setItem("omnigent.picker.model", "fable");
    let snapshotCount = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (
        url.split("?")[0] === "/v1/sessions/conv_cn_delayed_removed" &&
        (init?.method ?? "GET") === "GET"
      ) {
        snapshotCount += 1;
        return mockResponse({
          id: "conv_cn_delayed_removed",
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          model_override: null,
          model_options: snapshotCount === 1 ? [] : CLAUDE_MODEL_OPTIONS,
        });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "fable" });
    await useChatStore.getState().switchTo("conv_cn_delayed_removed");
    handleSessionEvent({
      type: "session_model_options",
      conversationId: "conv_cn_delayed_removed",
    });
    await tick();

    expect(
      patchCallsFor("conv_cn_delayed_removed").some((patch) => "model_override" in patch),
    ).toBe(false);
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
    window.localStorage.removeItem("omnigent.picker.model");
  });

  it("does NOT apply a sticky model to a routing-enabled session", async () => {
    // Intelligent routing owns model selection: the bind-time sticky handoff
    // must NOT silently re-pin the last-used model, or the server's
    // `model_override is None` routing guard would skip and the judge would
    // never run. (This is the claude-native repro: new chat + routing on.)
    seedSession("conv_routing", []);
    withSnapshot("conv_routing", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      cost_control_mode_override: "on",
      model_override: null,
    });

    useChatStore.setState({ sessionModelOverride: "claude-opus-4-7" });
    await useChatStore.getState().switchTo("conv_routing");

    // No model_override PATCH fired (contrast the handoff test above).
    const patches = patchCallsFor("conv_routing");
    expect(patches.some((p) => "model_override" in p)).toBe(false);
    // …and the session is not mislabeled as pinned to the sticky model.
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
  });

  it("binds an empty codex-native session without applying prior configuration", async () => {
    seedSession("conv_codex", []);
    withSnapshot("conv_codex", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      model_options: [
        {
          id: "gpt-5.4",
          model: "databricks-gpt-5-4",
          displayName: "GPT-5.4",
          defaultReasoningEffort: "high",
          supportedReasoningEfforts: [
            { reasoningEffort: "low", description: "Low" },
            { reasoningEffort: "medium", description: "Medium" },
            { reasoningEffort: "high", description: "High" },
            { reasoningEffort: "xhigh", description: "Extra high" },
          ],
          isDefault: false,
        },
      ],
    });

    useChatStore.setState({
      sessionReasoningEffort: "xhigh",
      sessionModelOverride: "gpt-5.4",
    });
    await useChatStore.getState().switchTo("conv_codex");

    const patches = patchCallsFor("conv_codex");
    expect(patches.some((p) => "reasoning_effort" in p)).toBe(false);
    expect(patches.some((p) => "model_override" in p)).toBe(false);

    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBeNull();
    expect(state.sessionReasoningEffort).toBeNull();
  });

  it("binds a child session from its own snapshot only", async () => {
    seedSession("conv_child", []);
    withSnapshot("conv_child", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      parent_session_id: "conv_parent",
      model_options: CLAUDE_MODEL_OPTIONS,
    });

    useChatStore.setState({
      sessionReasoningEffort: "xhigh",
      sessionModelOverride: "opus",
    });
    await useChatStore.getState().switchTo("conv_child");

    const patches = patchCallsFor("conv_child");
    expect(patches.some((p) => "reasoning_effort" in p)).toBe(false);
    expect(patches.some((p) => "model_override" in p)).toBe(false);

    const state = useChatStore.getState();
    expect(state.sessionReasoningEffort).toBeNull();
    expect(state.sessionModelOverride).toBeNull();
  });

  it("does NOT PATCH a non-Claude sticky model onto a claude-native session", async () => {
    // Regression: `sessionModelOverride` is a single global pick shared across
    // harnesses, so it can hold a Codex default like `gpt-5.4`. Handing
    // that to a claude-native session would persist model_override=gpt-5.4
    // and launch Claude Code with `--model gpt-5.4`, which it can't run.
    // The handoff must skip a non-Claude model and leave the session on its
    // own default (model_override untouched).
    seedSession("conv_cn_gpt", []);
    withSnapshot("conv_cn_gpt", { labels: { "omnigent.wrapper": "claude-code-native-ui" } });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "gpt-5.4" });
    await useChatStore.getState().switchTo("conv_cn_gpt");

    const patches = patchCallsFor("conv_cn_gpt");
    expect(patches.some((p) => "model_override" in p)).toBe(false);
  });

  it("does NOT PATCH a removed Claude alias onto a new session", async () => {
    seedSession("conv_cn_removed", []);
    withSnapshot("conv_cn_removed", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      model_options: CLAUDE_MODEL_OPTIONS,
    });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "fable" });
    await useChatStore.getState().switchTo("conv_cn_removed");

    expect(patchCallsFor("conv_cn_removed").some((p) => "model_override" in p)).toBe(false);
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
  });

  it("does NOT PATCH a non-Codex sticky model onto a codex-native session", async () => {
    // Same guard in the opposite direction: a Claude alias from the global
    // picker must not be handed to Codex app-server as its next-turn model.
    seedSession("conv_codex_claude", []);
    withSnapshot("conv_codex_claude", { labels: { "omnigent.wrapper": "codex-native-ui" } });

    useChatStore.setState({ sessionReasoningEffort: null, sessionModelOverride: "opus" });
    await useChatStore.getState().switchTo("conv_codex_claude");

    const patches = patchCallsFor("conv_codex_claude");
    expect(patches.some((p) => "model_override" in p)).toBe(false);
  });

  it("shows a claude-native session's stamped effort and does not overwrite it", async () => {
    seedSession("conv_cn_eff", []);
    withSnapshot("conv_cn_eff", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      reasoning_effort: "medium",
    });

    useChatStore.setState({ sessionReasoningEffort: "high", sessionModelOverride: null });
    await useChatStore.getState().switchTo("conv_cn_eff");

    const patches = patchCallsFor("conv_cn_eff");
    // Existing server effort wins over the sticky picker value.
    expect(patches.some((p) => "reasoning_effort" in p)).toBe(false);
    expect(useChatStore.getState().sessionReasoningEffort).toBe("medium");
  });

  it("binds a custom session without retaining another session's configuration", async () => {
    seedSession("conv_other", []);
    // No terminal/native labels → custom web agent.
    withSnapshot("conv_other", { labels: {} });

    useChatStore.setState({
      sessionReasoningEffort: "high",
      sessionModelOverride: "claude-opus-4-7",
    });
    await useChatStore.getState().switchTo("conv_other");

    const patches = patchCallsFor("conv_other");
    expect(patches.some((p) => "reasoning_effort" in p)).toBe(false);
    expect(patches.some((p) => "model_override" in p)).toBe(false);

    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBeNull();
    expect(state.sessionReasoningEffort).toBeNull();
  });

  it("does NOT PATCH effort on an active custom session", async () => {
    seedSession("conv_custom", []);
    withSnapshot("conv_custom", { labels: {} });
    await useChatStore.getState().switchTo("conv_custom");
    fetchMock.mockClear();

    await useChatStore.getState().setEffort("high");

    expect(patchCallsFor("conv_custom")).toEqual([]);
    expect(useChatStore.getState().sessionReasoningEffort).toBeNull();
  });

  it("PATCHes effort on an active claude-native session", async () => {
    seedSession("conv_supported", []);
    withSnapshot("conv_supported", { labels: { "omnigent.wrapper": "claude-code-native-ui" } });
    await useChatStore.getState().switchTo("conv_supported");
    fetchMock.mockClear();
    window.localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { model: "haiku", effort: "low" } }),
    );

    await useChatStore.getState().setEffort("high");

    expect(patchCallsFor("conv_supported")).toEqual([{ reasoning_effort: "high" }]);
    expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
    expect(
      JSON.parse(window.localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}"),
    ).toEqual({ "claude-native": { model: "haiku", effort: "low" } });
    expect(window.localStorage.getItem("omnigent.picker.effort")).toBeNull();
  });

  it("PATCHes effort on an active codex-native session", async () => {
    seedSession("conv_codex_supported", []);
    withSnapshot("conv_codex_supported", { labels: { "omnigent.wrapper": "codex-native-ui" } });
    await useChatStore.getState().switchTo("conv_codex_supported");
    fetchMock.mockClear();

    await useChatStore.getState().setEffort("high");

    expect(patchCallsFor("conv_codex_supported")).toEqual([{ reasoning_effort: "high" }]);
    expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
  });

  const refusePatch = (
    sessionId: string,
    refuses: (body: Record<string, unknown>) => boolean,
    message: string,
    gate?: Promise<void>,
  ) => {
    // Chain to the session snapshot handler so a post-refusal lookup reads the server's value.
    const serve = fetchMock.getMockImplementation() ?? defaultFetchHandler;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const body = init?.method === "PATCH" ? JSON.parse(String(init.body)) : {};
      if (url.split("?")[0] === `/v1/sessions/${sessionId}` && refuses(body)) {
        await gate;
        return mockResponse(
          { error: { code: "runner_unavailable", message } },
          { ok: false, status: 503 },
        );
      }
      return serve(input, init);
    });
  };
  const failSessionLookups = (sessionId: string) => {
    const serve = fetchMock.getMockImplementation() ?? defaultFetchHandler;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.split("?")[0] === `/v1/sessions/${sessionId}` && (init?.method ?? "GET") === "GET") {
        return mockResponse(
          { error: { code: "internal", message: "Session lookup failed" } },
          { ok: false, status: 500 },
        );
      }
      return serve(input, init);
    });
  };
  const refuseEffortPatch = (sessionId: string, gate?: Promise<void>) =>
    refusePatch(
      sessionId,
      (body) => body.reasoning_effort === "high",
      "The terminal did not apply the reasoning effort change. Please try again.",
      gate,
    );

  it("rolls back a model pick the server refuses to apply", async () => {
    seedSession("conv_model_refused", []);
    withSnapshot("conv_model_refused", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      model_override: "claude-sonnet-4-6",
    });
    await useChatStore.getState().switchTo("conv_model_refused");
    refusePatch(
      "conv_model_refused",
      (body) => "model_override" in body,
      "The terminal did not apply the model change. The previous selection has been restored.",
    );

    await expect(
      useChatStore.getState().setModel("claude-opus-4-7", { expectConfirmation: true }),
    ).rejects.toThrow("did not apply the model change");

    expect(useChatStore.getState().sessionModelOverride).toBe("claude-sonnet-4-6");
    expect(useChatStore.getState().pendingModelChange).toBeNull();
  });

  it("rolls back a Codex effort the server refuses to apply", async () => {
    seedSession("conv_codex_refused", []);
    withSnapshot("conv_codex_refused", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      reasoning_effort: "low",
    });
    await useChatStore.getState().switchTo("conv_codex_refused");
    refuseEffortPatch("conv_codex_refused");
    fetchMock.mockClear();

    await expect(useChatStore.getState().setEffort("high")).rejects.toThrow(
      "did not apply the reasoning effort change",
    );

    expect(patchCallsFor("conv_codex_refused")).toEqual([{ reasoning_effort: "high" }]);
    expect(useChatStore.getState().sessionReasoningEffort).toBe("low");
  });

  it("rolls back a Codex effort when the session lookup fails", async () => {
    seedSession("conv_codex_lookup_failed", []);
    withSnapshot("conv_codex_lookup_failed", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      reasoning_effort: "low",
    });
    await useChatStore.getState().switchTo("conv_codex_lookup_failed");
    client.removeQueries({ queryKey: ["session", "conv_codex_lookup_failed"] });
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (
        url.startsWith("/v1/sessions/conv_codex_lookup_failed?") &&
        (init?.method ?? "GET") === "GET"
      ) {
        return mockResponse(
          { error: { code: "internal", message: "Session lookup failed" } },
          { ok: false, status: 500 },
        );
      }
      return defaultFetchHandler(input, init);
    });
    fetchMock.mockClear();

    await expect(useChatStore.getState().setEffort("high")).rejects.toThrow();

    expect(patchCallsFor("conv_codex_lookup_failed")).toEqual([]);
    expect(useChatStore.getState().sessionReasoningEffort).toBe("low");
  });

  it("restores the server's effort when two overlapping effort picks are refused", async () => {
    seedSession("conv_codex_double_refusal", []);
    withSnapshot("conv_codex_double_refusal", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      reasoning_effort: "low",
    });
    await useChatStore.getState().switchTo("conv_codex_double_refusal");
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    refusePatch(
      "conv_codex_double_refusal",
      (body) => body.reasoning_effort === "high" || body.reasoning_effort === "medium",
      "The terminal did not apply the reasoning effort change. Please try again.",
      gate,
    );

    const first = useChatStore.getState().setEffort("high");
    const second = useChatStore.getState().setEffort("medium");
    release();

    await expect(first).rejects.toThrow("did not apply the reasoning effort change");
    await expect(second).rejects.toThrow("did not apply the reasoning effort change");
    expect(useChatStore.getState().sessionReasoningEffort).toBe("low");
  });

  it("restores the server's model when two overlapping model picks are refused", async () => {
    seedSession("conv_model_double_refusal", []);
    withSnapshot("conv_model_double_refusal", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      model_override: "claude-sonnet-4-6",
    });
    await useChatStore.getState().switchTo("conv_model_double_refusal");
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    refusePatch(
      "conv_model_double_refusal",
      (body) => "model_override" in body,
      "The terminal did not apply the model change. The previous selection has been restored.",
      gate,
    );

    const first = useChatStore.getState().setModel("claude-opus-4-7", { expectConfirmation: true });
    const second = useChatStore
      .getState()
      .setModel("claude-haiku-4-5", { expectConfirmation: true });
    release();

    await expect(first).rejects.toThrow("did not apply the model change");
    await expect(second).rejects.toThrow("did not apply the model change");
    expect(useChatStore.getState().sessionModelOverride).toBe("claude-sonnet-4-6");
    expect(useChatStore.getState().pendingModelChange).toBeNull();
  });

  it("restores the confirmed effort when overlapping refusals cannot read the server", async () => {
    seedSession("conv_codex_refusal_offline", []);
    withSnapshot("conv_codex_refusal_offline", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      reasoning_effort: "low",
    });
    await useChatStore.getState().switchTo("conv_codex_refusal_offline");
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    refusePatch(
      "conv_codex_refusal_offline",
      (body) => body.reasoning_effort === "high" || body.reasoning_effort === "medium",
      "The terminal did not apply the reasoning effort change. Please try again.",
      gate,
    );
    failSessionLookups("conv_codex_refusal_offline");

    const first = useChatStore.getState().setEffort("high");
    const second = useChatStore.getState().setEffort("medium");
    release();

    await expect(first).rejects.toThrow("did not apply the reasoning effort change");
    await expect(second).rejects.toThrow("did not apply the reasoning effort change");
    // Neither pick applied, so the fallback is the last confirmed effort, not "high".
    expect(useChatStore.getState().sessionReasoningEffort).toBe("low");
  });

  it("restores the confirmed model when overlapping refusals cannot read the server", async () => {
    seedSession("conv_model_refusal_offline", []);
    withSnapshot("conv_model_refusal_offline", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      model_override: "claude-sonnet-4-6",
    });
    await useChatStore.getState().switchTo("conv_model_refusal_offline");
    let release = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    refusePatch(
      "conv_model_refusal_offline",
      (body) => "model_override" in body,
      "The terminal did not apply the model change. The previous selection has been restored.",
      gate,
    );
    failSessionLookups("conv_model_refusal_offline");

    const first = useChatStore.getState().setModel("claude-opus-4-7", { expectConfirmation: true });
    const second = useChatStore
      .getState()
      .setModel("claude-haiku-4-5", { expectConfirmation: true });
    release();

    await expect(first).rejects.toThrow("did not apply the model change");
    await expect(second).rejects.toThrow("did not apply the model change");
    expect(useChatStore.getState().sessionModelOverride).toBe("claude-sonnet-4-6");
    expect(useChatStore.getState().pendingModelChange).toBeNull();
  });

  it("keeps a newer effort pick when an earlier refused change settles", async () => {
    seedSession("conv_codex_refused_race", []);
    withSnapshot("conv_codex_refused_race", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      reasoning_effort: "low",
    });
    await useChatStore.getState().switchTo("conv_codex_refused_race");
    let release = () => {};
    refuseEffortPatch(
      "conv_codex_refused_race",
      new Promise<void>((resolve) => {
        release = resolve;
      }),
    );

    const refused = useChatStore.getState().setEffort("high");
    await useChatStore.getState().setEffort("medium");
    release();

    await expect(refused).rejects.toThrow("did not apply the reasoning effort change");
    expect(useChatStore.getState().sessionReasoningEffort).toBe("medium");
  });

  it("keeps a newer model pick when an earlier refused change settles", async () => {
    seedSession("conv_model_refused_race", []);
    withSnapshot("conv_model_refused_race", {
      labels: { "omnigent.wrapper": "codex-native-ui" },
      model_override: "gpt-5.4",
    });
    await useChatStore.getState().switchTo("conv_model_refused_race");
    let release = () => {};
    refusePatch(
      "conv_model_refused_race",
      (body) => body.model_override === "gpt-6-sol",
      "The terminal did not apply the model change. The previous selection has been restored.",
      new Promise<void>((resolve) => {
        release = resolve;
      }),
    );
    // The newer pick applies, and the server echoes it like a real PATCH.
    const serve = fetchMock.getMockImplementation() ?? defaultFetchHandler;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const body = init?.method === "PATCH" ? JSON.parse(String(init.body)) : {};
      if (body.model_override === "gpt-5.5") {
        return mockResponse({ id: "conv_model_refused_race", model_override: "gpt-5.5" });
      }
      return serve(input, init);
    });

    const refused = useChatStore.getState().setModel("gpt-6-sol");
    await useChatStore.getState().setModel("gpt-5.5");
    release();

    await expect(refused).rejects.toThrow("did not apply the model change");
    expect(useChatStore.getState().sessionModelOverride).toBe("gpt-5.5");
  });

  it("hydrates Codex Plan mode from the session label", async () => {
    seedSession("conv_plan", []);
    withSnapshot("conv_plan", {
      labels: {
        "omnigent.wrapper": "codex-native-ui",
        "omnigent.codex_native.collaboration_mode": "plan",
      },
    });

    await useChatStore.getState().switchTo("conv_plan");

    expect(useChatStore.getState().codexPlanMode).toBe(true);
  });

  it("ignores Codex Plan mode labels on non-Codex sessions", async () => {
    seedSession("conv_not_codex_plan", []);
    withSnapshot("conv_not_codex_plan", {
      labels: {
        "omnigent.codex_native.collaboration_mode": "plan",
      },
    });

    await useChatStore.getState().switchTo("conv_not_codex_plan");

    expect(useChatStore.getState().codexPlanMode).toBe(false);
  });

  it("PATCHes Codex Plan mode and settles from the returned labels", async () => {
    seedSession("conv_plan_toggle", []);
    withSnapshot("conv_plan_toggle", { labels: { "omnigent.wrapper": "codex-native-ui" } });
    await useChatStore.getState().switchTo("conv_plan_toggle");
    fetchMock.mockClear();

    await useChatStore.getState().setCodexPlanMode(true);

    expect(patchCallsFor("conv_plan_toggle")).toEqual([{ collaboration_mode: "plan" }]);
    expect(useChatStore.getState().codexPlanMode).toBe(true);
  });

  it("rolls back Codex Plan mode when the PATCH is rejected", async () => {
    seedSession("conv_plan_failure", []);
    withSnapshot("conv_plan_failure", { labels: { "omnigent.wrapper": "codex-native-ui" } });
    await useChatStore.getState().switchTo("conv_plan_failure");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const path = url.split("?")[0]!;
      if (path === "/v1/sessions/conv_plan_failure" && init?.method === "PATCH") {
        return mockResponse(
          {
            error: {
              code: "runner_unavailable",
              message: "Could not enter Plan mode: no live Codex runner is available.",
            },
          },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });
    fetchMock.mockClear();

    await expect(useChatStore.getState().setCodexPlanMode(true)).rejects.toThrow(
      "Could not enter Plan mode",
    );

    expect(patchCallsFor("conv_plan_failure")).toEqual([{ collaboration_mode: "plan" }]);
    expect(useChatStore.getState().codexPlanMode).toBe(false);
    expect(sessionLabels.get("conv_plan_failure")).not.toHaveProperty(
      "omnigent.codex_native.collaboration_mode",
    );
  });

  it("hydrates Codex approval mode from the label on switch", async () => {
    seedSession("conv_approval_hydrate", []);
    withSnapshot("conv_approval_hydrate", {
      labels: {
        "omnigent.wrapper": "codex-native-ui",
        "omnigent.codex_native.approval_mode": "approve-for-me",
      },
    });

    await useChatStore.getState().switchTo("conv_approval_hydrate");

    expect(useChatStore.getState().codexApprovalMode).toBe("approve-for-me");
  });

  it("leaves Codex approval mode empty when the label is absent", async () => {
    // Label-only reader: no label means unset (the picker shows a
    // placeholder), never a guessed default.
    seedSession("conv_approval_unset", []);
    withSnapshot("conv_approval_unset", { labels: { "omnigent.wrapper": "codex-native-ui" } });

    await useChatStore.getState().switchTo("conv_approval_unset");

    expect(useChatStore.getState().codexApprovalMode).toBe("");
  });

  it("leaves Codex approval mode empty on a non-Codex session", async () => {
    seedSession("conv_approval_non_codex", []);
    withSnapshot("conv_approval_non_codex", {
      labels: { "omnigent.codex_native.approval_mode": "approve-for-me" },
    });

    await useChatStore.getState().switchTo("conv_approval_non_codex");

    expect(useChatStore.getState().codexApprovalMode).toBe("");
  });

  it("PATCHes Codex approval mode and settles from the returned label", async () => {
    seedSession("conv_approval_toggle", []);
    withSnapshot("conv_approval_toggle", { labels: { "omnigent.wrapper": "codex-native-ui" } });
    await useChatStore.getState().switchTo("conv_approval_toggle");
    fetchMock.mockClear();

    await useChatStore.getState().setCodexApprovalMode("approve-for-me");

    expect(patchCallsFor("conv_approval_toggle")).toEqual([{ approval_mode: "approve-for-me" }]);
    expect(useChatStore.getState().codexApprovalMode).toBe("approve-for-me");
  });

  it("rolls back Codex approval mode when the PATCH is rejected", async () => {
    seedSession("conv_approval_failure", []);
    withSnapshot("conv_approval_failure", { labels: { "omnigent.wrapper": "codex-native-ui" } });
    await useChatStore.getState().switchTo("conv_approval_failure");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const path = url.split("?")[0]!;
      if (path === "/v1/sessions/conv_approval_failure" && init?.method === "PATCH") {
        return mockResponse(
          {
            error: {
              code: "runner_unavailable",
              message: "Could not switch to approve-for-me approval mode: no live Codex runner.",
            },
          },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });
    fetchMock.mockClear();

    await expect(useChatStore.getState().setCodexApprovalMode("approve-for-me")).rejects.toThrow(
      "Could not switch to approve-for-me approval mode",
    );

    expect(patchCallsFor("conv_approval_failure")).toEqual([{ approval_mode: "approve-for-me" }]);
    // Rolls back to the pre-switch value; with no label yet, that's the unset
    // empty string — never the optimistic value.
    expect(useChatStore.getState().codexApprovalMode).toBe("");
    expect(sessionLabels.get("conv_approval_failure")).not.toHaveProperty(
      "omnigent.codex_native.approval_mode",
    );
  });

  it.each([
    {
      wrapper: "codex-native-ui",
      setter: "setCodexApprovalMode",
      field: "codexApprovalMode",
      key: "approval_mode",
      mode: "approve-for-me",
    },
    {
      wrapper: "claude-code-native-ui",
      setter: "setClaudePermissionMode",
      field: "claudePermissionMode",
      key: "permission_mode",
      mode: "auto",
    },
  ] as const)(
    "switches a background session's $field without touching the active one",
    async ({ wrapper, setter, field, key, mode }) => {
      const cellId = `conv_${key}_cell`;
      const activeId = `conv_${key}_active`;
      for (const id of [cellId, activeId]) {
        seedSession(id, []);
        withSnapshot(id, { labels: { "omnigent.wrapper": wrapper } });
      }
      await useChatStore.getState().switchTo(cellId);
      await useChatStore.getState().switchTo(activeId);
      const cell = () => conversationRegistry.peek(cellId)!.getState();
      fetchMock.mockClear();

      await useChatStore.getState()[setter](mode, cellId);

      expect(patchCallsFor(cellId)).toEqual([{ [key]: mode }]);
      expect(patchCallsFor(activeId)).toEqual([]);
      expect(cell()[field]).toBe(mode);
      expect(useChatStore.getState()[field]).toBe("");

      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const path = (typeof input === "string" ? input : input.toString()).split("?")[0]!;
        if (path === `/v1/sessions/${cellId}` && init?.method === "PATCH")
          return mockResponse(
            { error: { code: "runner_unavailable" } },
            { ok: false, status: 503 },
          );
        return defaultFetchHandler(input, init);
      });
      await expect(useChatStore.getState()[setter]("default", cellId)).rejects.toThrow();

      // The rejected switch rolls back only the targeted session.
      expect(cell()[field]).toBe(mode);
      expect(useChatStore.getState()[field]).toBe("");
    },
  );

  it("changes a background session's model, effort and routing, leaving the active one", async () => {
    const cellId = "conv_settings_cell";
    const activeId = "conv_settings_active";
    for (const id of [cellId, activeId]) {
      seedSession(id, []);
      sessionLabels.set(id, { "omnigent.wrapper": "claude-code-native-ui" });
    }
    // Echo a model pick like the real server ("default" clears it), so turning
    // routing on must clear the pinned model.
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = defaultFetchHandler(input, init);
      const patch: Record<string, unknown> =
        init?.method === "PATCH" ? JSON.parse(String(init.body)) : {};
      if (!("model_override" in patch)) return response;
      const model = patch.model_override === "default" ? null : patch.model_override;
      return mockResponse({ ...(await response.json()), model_override: model });
    });
    await useChatStore.getState().switchTo(cellId);
    await useChatStore.getState().switchTo(activeId);
    useChatStore.setState({ sessionModelOverride: null, sessionReasoningEffort: "low" });
    const cell = () => conversationRegistry.peek(cellId)!.getState();
    fetchMock.mockClear();

    await useChatStore.getState().setModel("sonnet", { sessionId: cellId });
    expect(cell().sessionModelOverride).toBe("sonnet");
    await useChatStore.getState().setEffort("high", cellId);
    await useChatStore.getState().setCostControlMode("on", cellId);

    expect(patchCallsFor(cellId)).toEqual([
      { model_override: "sonnet" },
      { reasoning_effort: "high" },
      { cost_control_mode_override: "on", model_override: "default" },
    ]);
    expect(patchCallsFor(activeId)).toEqual([]);
    expect(cell()).toMatchObject({
      sessionModelOverride: null,
      sessionReasoningEffort: "high",
      costControlModeOverride: "on",
    });
    expect(useChatStore.getState()).toMatchObject({
      conversationId: activeId,
      sessionModelOverride: null,
      sessionReasoningEffort: "low",
      costControlModeOverride: null,
    });
  });

  it("waits out a rate-limited permission-mode switch and lands it instead of rolling back", async () => {
    // ChatPage counts a Shift+Tab press as landed when the store holds the asked-for mode
    // once it settles, so a refused press that lands keeps the next press on course.
    const id = "conv_mode_rate_limited";
    seedSession(id, []);
    withSnapshot(id, { labels: { "omnigent.wrapper": "claude-code-native-ui" } });
    await useChatStore.getState().switchTo(id);
    let patches = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const path = (typeof input === "string" ? input : input.toString()).split("?")[0]!;
      if (path === `/v1/sessions/${id}` && init?.method === "PATCH" && (patches += 1) === 1)
        return mockResponse(
          { error_code: "REQUEST_LIMIT_EXCEEDED", message: "Too many requests." },
          { ok: false, status: 429 },
        );
      return defaultFetchHandler(input, init);
    });
    fetchMock.mockClear();

    await useChatStore.getState().setClaudePermissionMode("plan");

    expect(patchCallsFor(id)).toEqual([{ permission_mode: "plan" }, { permission_mode: "plan" }]);
    expect(useChatStore.getState().claudePermissionMode).toBe("plan");
  });

  it("drops a model pick a newer one replaced while it waited out a rate limit", async () => {
    const id = "conv_model_superseded";
    seedSession(id, []);
    await useChatStore.getState().switchTo(id);
    useChatStore.setState({ sessionModelOverride: null });
    let patches = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = (typeof input === "string" ? input : input.toString()).split("?")[0]!;
      if (path !== `/v1/sessions/${id}` || init?.method !== "PATCH")
        return defaultFetchHandler(input, init);
      if ((patches += 1) === 1)
        return mockResponse(
          { error_code: "REQUEST_LIMIT_EXCEEDED", message: "Too many requests." },
          { ok: false, status: 429 },
        );
      const response = defaultFetchHandler(input, init);
      const { model_override } = JSON.parse(String(init.body)) as { model_override: string };
      return mockResponse({ ...(await response.json()), model_override });
    });
    fetchMock.mockClear();

    // The older pick waits for the harness to confirm it; the newer one doesn't.
    const older = useChatStore.getState().setModel("model-a", { expectConfirmation: true });
    await vi.waitFor(() => expect(patches).toBe(1));
    await useChatStore.getState().setModel("model-b");

    // The older pick neither fails nor rolls back over the newer one, and its retry never goes out.
    // It resolves false, so a caller's follow-up steps for it don't run.
    await expect(older).resolves.toBe(false);
    expect(useChatStore.getState().pendingModelChange).toBeNull();
    expect(patchCallsFor(id)).toEqual([
      { model_override: "model-a" },
      { model_override: "model-b" },
    ]);
    expect(useChatStore.getState().sessionModelOverride).toBe("model-b");
  });

  it("keeps a model pick made while turning routing on waits out a rate limit, and turns routing back off", async () => {
    const id = "conv_routing_superseded";
    seedSession(id, []);
    await useChatStore.getState().switchTo(id);
    useChatStore.setState({ sessionModelOverride: "model-a", costControlModeOverride: null });
    let patches = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = (typeof input === "string" ? input : input.toString()).split("?")[0]!;
      if (path !== `/v1/sessions/${id}` || init?.method !== "PATCH")
        return defaultFetchHandler(input, init);
      if ((patches += 1) === 1)
        return mockResponse(
          { error_code: "REQUEST_LIMIT_EXCEEDED", message: "Too many requests." },
          { ok: false, status: 429 },
        );
      const response = defaultFetchHandler(input, init);
      const { model_override } = JSON.parse(String(init.body)) as { model_override: string };
      return mockResponse({ ...(await response.json()), model_override });
    });
    fetchMock.mockClear();

    // Turning routing on clears the pinned model in the same PATCH, which is refused.
    const routing = useChatStore.getState().setCostControlMode("on");
    await vi.waitFor(() => expect(patches).toBe(1));
    // The user pins a model before that retry: it replaces the waiting routing change.
    await expect(useChatStore.getState().setModel("model-x")).resolves.toBe(true);
    await routing;

    // Routing's retry never goes out to clear model-x, and the routing switch goes back.
    expect(patchCallsFor(id)).toEqual([
      { cost_control_mode_override: "on", model_override: "default" },
      { model_override: "model-x" },
    ]);
    expect(useChatStore.getState()).toMatchObject({
      sessionModelOverride: "model-x",
      costControlModeOverride: null,
    });
  });

  /**
   * Answer the session's reads and PATCHes from *server*, applying each PATCH it lets
   * through; *answerPatch* picks a PATCH's answer by its turn (from 1).
   */
  function serveSessionSettings(
    id: string,
    server: Record<string, unknown>,
    answerPatch: (turn: number, answer: () => Promise<Response>) => Promise<Response> | undefined,
  ) {
    let patches = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = (typeof input === "string" ? input : input.toString()).split("?")[0]!;
      if (path !== `/v1/sessions/${id}`) return defaultFetchHandler(input, init);
      const answer = async () =>
        mockResponse({
          ...(await defaultFetchHandler(input, { method: "GET" }).json()),
          ...server,
        });
      if (init?.method !== "PATCH") return answer();
      patches += 1;
      const refused = answerPatch(patches, answer);
      if (refused !== undefined) return refused;
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      for (const [key, value] of Object.entries(body))
        server[key] = value === "default" ? null : value;
      return answer();
    });
    return () => patches;
  }

  const rateLimited = () =>
    Promise.resolve(
      mockResponse(
        { error_code: "REQUEST_LIMIT_EXCEEDED", message: "Too many requests." },
        { ok: false, status: 429 },
      ),
    );

  it("adopts the server's routing when a routing change a model pick replaced landed anyway", async () => {
    const id = "conv_routing_landed";
    seedSession(id, []);
    await useChatStore.getState().switchTo(id);
    useChatStore.setState({ sessionModelOverride: "model-a", costControlModeOverride: null });
    const server: Record<string, unknown> = {
      model_override: "model-a",
      cost_control_mode_override: null,
    };
    let answerRetry: () => void = () => {};
    const patches = serveSessionSettings(id, server, (turn, answer) => {
      if (turn === 1) return rateLimited();
      if (turn !== 2) return undefined;
      // Routing's retry reaches the server (routing on, model cleared), but its answer is
      // still on the way back when the model pick goes out.
      server.cost_control_mode_override = "on";
      server.model_override = null;
      return new Promise((resolve) => {
        answerRetry = () => resolve(answer());
      });
    });
    fetchMock.mockClear();

    const routing = useChatStore.getState().setCostControlMode("on");
    await vi.waitFor(() => expect(patches()).toBe(2), { timeout: 5_000 });
    await expect(useChatStore.getState().setModel("model-x")).resolves.toBe(true);
    answerRetry();
    await routing;

    // The server holds both: routing turned on, then the newer pick pinned model-x.
    expect(server).toMatchObject({ cost_control_mode_override: "on", model_override: "model-x" });
    expect(useChatStore.getState()).toMatchObject({
      sessionModelOverride: "model-x",
      costControlModeOverride: "on",
    });
  });

  it("puts back the model a routing change cleared when a newer routing pick replaced it", async () => {
    const id = "conv_routing_off_supersedes";
    seedSession(id, []);
    await useChatStore.getState().switchTo(id);
    useChatStore.setState({ sessionModelOverride: "model-a", costControlModeOverride: null });
    const server: Record<string, unknown> = {
      model_override: "model-a",
      cost_control_mode_override: null,
    };
    const patches = serveSessionSettings(id, server, (turn) =>
      turn === 1 ? rateLimited() : undefined,
    );
    fetchMock.mockClear();

    // Routing on clears the pinned model in the same PATCH, which is refused...
    const routing = useChatStore.getState().setCostControlMode("on");
    await vi.waitFor(() => expect(patches()).toBe(1));
    // ...and routing is turned back off before its retry, from a picker that isn't busy.
    await useChatStore.getState().setCostControlMode("off");
    await routing;

    // The model was never cleared on the server, so the store shows it again.
    expect(server).toMatchObject({ cost_control_mode_override: "off", model_override: "model-a" });
    expect(useChatStore.getState()).toMatchObject({
      sessionModelOverride: "model-a",
      costControlModeOverride: "off",
    });
  });

  it("shows the server's permission mode when a newer pick fails after replacing a waiting one", async () => {
    // From two pickers (navigating away and back resets the chat's busy guard).
    const id = "conv_mode_replaced_then_failed";
    seedSession(id, []);
    withSnapshot(id, { labels: { "omnigent.wrapper": "claude-code-native-ui" } });
    await useChatStore.getState().switchTo(id);
    const server: Record<string, unknown> = {};
    serveSessionSettings(id, server, (turn) =>
      turn === 1
        ? rateLimited()
        : turn === 2
          ? Promise.resolve(
              mockResponse({ error: { code: "internal_error" } }, { ok: false, status: 500 }),
            )
          : undefined,
    );
    fetchMock.mockClear();

    // "plan" is refused and waits; "auto" replaces it and then fails outright.
    const plan = useChatStore.getState().setClaudePermissionMode("plan");
    await vi.waitFor(() => expect(patchCallsFor(id)).toHaveLength(1));
    await expect(useChatStore.getState().setClaudePermissionMode("auto")).rejects.toThrow();
    await plan;

    // Neither reached the server, so the store shows the server's mode, not the unsent "plan".
    expect(patchCallsFor(id)).toEqual([{ permission_mode: "plan" }, { permission_mode: "auto" }]);
    expect(useChatStore.getState().claudePermissionMode).toBe("");
  });

  it("drops a waiting model pick that a host switch's model clear replaced", async () => {
    const id = "conv_model_cleared_elsewhere";
    seedSession(id, []);
    await useChatStore.getState().switchTo(id);
    useChatStore.setState({ sessionModelOverride: "model-a" });
    const server: Record<string, unknown> = { model_override: "model-a" };
    serveSessionSettings(id, server, (turn) => (turn === 1 ? rateLimited() : undefined));
    fetchMock.mockClear();

    const pick = useChatStore.getState().setModel("model-x");
    await vi.waitFor(() => expect(patchCallsFor(id)).toHaveLength(1));
    // The Switch Host dialog clears the model outside the store, replacing the waiting pick.
    await updateSession(id, { runnerId: "", modelOverride: null, silent: true });

    await expect(pick).resolves.toBe(false);
    expect(server).toMatchObject({ model_override: null });
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
  });

  it("leaves a session that isn't loaded alone", async () => {
    const store = useChatStore.getState();
    await store.setModel("sonnet", { sessionId: "conv_not_loaded" });
    await store.setEffort("high", "conv_not_loaded");
    await store.setCostControlMode("on", "conv_not_loaded");
    expect(patchCallsFor("conv_not_loaded")).toEqual([]);
  });

  it("hydrates server-side model and effort without PATCHing", async () => {
    seedSession("conv_existing", []);
    withSnapshot("conv_existing", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      reasoning_effort: "low",
      model_override: "claude-sonnet-4-6",
    });

    useChatStore.setState({
      sessionReasoningEffort: "high",
      sessionModelOverride: "claude-opus-4-7",
    });
    await useChatStore.getState().switchTo("conv_existing");

    const patches = patchCallsFor("conv_existing");
    expect(patches.some((p) => "reasoning_effort" in p)).toBe(false);
    expect(patches.some((p) => "model_override" in p)).toBe(false);

    const state = useChatStore.getState();
    expect(state.sessionReasoningEffort).toBe("low");
    expect(state.sessionModelOverride).toBe("claude-sonnet-4-6");
  });

  it("keeps an empty custom-session model override empty", async () => {
    seedSession("conv_sticky_custom", []);
    withSnapshot("conv_sticky_custom", { labels: {} });

    useChatStore.setState({ sessionModelOverride: null });
    await useChatStore.getState().switchTo("conv_sticky_custom");

    const patches = patchCallsFor("conv_sticky_custom");
    expect(patches.some((p) => "model_override" in p)).toBe(false);

    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBeNull();
  });

  it("never surfaces the sticky as the session override (claude-native)", async () => {
    // The sticky is a UI preference, not a request: binding a session must
    // neither PATCH it nor present it as the session's active override.
    seedSession("conv_sticky_cn", []);
    withSnapshot("conv_sticky_cn", {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      model_options: CLAUDE_MODEL_OPTIONS,
    });

    useChatStore.setState({ sessionModelOverride: null });
    await useChatStore.getState().switchTo("conv_sticky_cn");

    expect(patchCallsFor("conv_sticky_cn").some((p) => "model_override" in p)).toBe(false);
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
  });

  it("does NOT surface a non-Claude sticky model as the session override (claude-native)", async () => {
    // The handoff skips a non-Claude sticky pick (Claude Code can't run
    // it), so it never becomes the session override.
    seedSession("conv_sticky_gpt", []);
    withSnapshot("conv_sticky_gpt", { labels: { "omnigent.wrapper": "claude-code-native-ui" } });

    useChatStore.setState({ sessionModelOverride: null });
    await useChatStore.getState().switchTo("conv_sticky_gpt");

    expect(patchCallsFor("conv_sticky_gpt").some((p) => "model_override" in p)).toBe(false);
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
  });
});

describe("chatStore — startStreamPump reconnect loop", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof startStreamPump>[2];
  const getState = useChatStore.getState as unknown as Parameters<typeof startStreamPump>[3];

  /** Route `/stream` opens to controllable sinks; everything else hits the
   *  default handler. Returns the growing list of opened stream sinks. */
  function routeStreamOpens(epochs: readonly string[] = []): StreamSink[] {
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        const response = mockResponse(null, { bodyStream: sink.stream });
        const epoch = epochs[sinks.length - 1];
        if (epoch) response.headers.set("x-omnigent-stream-epoch", epoch);
        return response;
      }
      return defaultFetchHandler(input, init);
    });
    return sinks;
  }

  /** A 200 text/html login page, as an expired auth ingress answers a stream open. */
  function loginPageResponse(): Response {
    const html = pushableStream();
    html.push("<!doctype html><title>Login</title>");
    html.close();
    return mockResponse(null, { bodyStream: html.stream, contentType: "text/html" });
  }

  async function advanceWithHeartbeats(
    sink: StreamSink | (() => StreamSink),
    durationMs: number,
  ): Promise<void> {
    /* oxlint-disable no-await-in-loop */
    for (let elapsed = 0; elapsed < durationMs; elapsed += 15_000) {
      (typeof sink === "function" ? sink() : sink).push(sse("session.heartbeat", {}));
      await drainAsync(2);
      await vi.advanceTimersByTimeAsync(15_000);
    }
    /* oxlint-enable no-await-in-loop */
  }

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  // A real hook/store journey guards hidden polling and shared catch-up across shell consumers.
  exerciseHiddenPolling = async (reducedPolling, deferred) => {
    const id = "conv_visible_polls";
    let hidden = false;
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() =>
      hidden ? "hidden" : "visible",
    );
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const show = async (nextHidden: boolean) => {
      hidden = nextHidden;
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        await vi.advanceTimersByTimeAsync(1);
      });
    };
    seedSession(id, []);
    // The host task each status reconcile runs in, to tell a timer tick from the shown-tab catch-up.
    let currentTask: OmnigentBackgroundTaskKind | null = null;
    const statusTasks: (OmnigentBackgroundTaskKind | null)[] = [];
    setOmnigentHostConfig({
      runBackgroundTask: (kind, task) => {
        const previousTask = currentTask;
        currentTask = kind;
        try {
          task();
        } finally {
          currentTask = previousTask;
        }
      },
    });
    onTestFinished(() => setOmnigentHostConfig({}));
    const sinks = routeStreamOpens();
    const route = fetchMock.getMockImplementation()!;
    let resolveInfo!: (response: Response) => void;
    const infoResponse = new Promise<Response>((resolve) => {
      resolveInfo = resolve;
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (new URL(url, "http://test").pathname === `/v1/sessions/${id}`)
        statusTasks.push(currentTask);
      if (url === "/v1/info")
        return deferred
          ? infoResponse
          : mockResponse({ features: { reduced_ui_polling: reducedPolling } });
      if (url.startsWith("/health?"))
        return mockResponse({ sessions: { [id]: { runner_online: true } } });
      if (url.includes("/journal?")) return mockResponse(journalPage([journalEntry(0)]));
      return route(input, init);
    });
    if (deferred) expect(capabilities.getCachedServerInfo()).toBeNull();
    const initialInfo = capabilities.resolveServerInfo();
    if (!deferred) {
      const info = await initialInfo;
      const previousFeatures = info.features;
      info.features = { ...info.features, reduced_ui_polling: reducedPolling };
      onTestFinished(() => {
        info.features = previousFeatures;
      });
    }
    const controller = new AbortController();
    const bound = bindConversationForTest(id, { abortController: controller });
    const loop = startStreamPump(id, controller, bound.set, bound.get);
    const sessions = [{ id }];
    const view = renderHook(
      () => {
        useRunnerHealth(sessions);
        // The shell has consumers in the transcript, Tasks tab and tab-opening helper.
        useSessionJournal("conv_journal_fallback", true);
        useSessionJournal("conv_journal_fallback", true);
        return useSessionJournal("conv_journal_fallback", true);
      },
      {
        wrapper: ({ children }: { children: ReactNode }) =>
          createElement(QueryClientProvider, { client }, children),
      },
    );
    onTestFinished(async () => {
      view.unmount();
      controller.abort();
      for (const sink of sinks) sink.close();
      await loop;
      vi.restoreAllMocks();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    const counts = () => {
      const paths = fetchMock.mock.calls.map(
        ([url]) => new URL(String(url), "http://test").pathname,
      );
      return ["/health", `/v1/sessions/${id}`, "/v1/sessions/conv_journal_fallback/journal"].map(
        (path) => paths.filter((value) => value === path).length,
      );
    };
    expect(counts()).toEqual([1, 0, 1]);
    // Complete a fallback before hiding, as in a tab whose catch-up query is already cached.
    await act(async () => {
      await advanceWithHeartbeats(() => sinks.at(-1)!, 30_000);
    });
    await show(true);
    if (deferred) {
      await act(async () => {
        resolveInfo(mockResponse({ features: { reduced_ui_polling: true } }));
        await initialInfo;
      });
      expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/v1/info")).toHaveLength(1);
    }
    const before = counts();
    statusTasks.length = 0;
    await act(async () => {
      await advanceWithHeartbeats(() => sinks.at(-1)!, 75_000);
    });
    expect(counts().map((count, index) => count - before[index])).toEqual(
      reducedPolling ? [0, 0, 0] : [7, 1, 6],
    );
    await show(false);
    expect(counts().map((count, index) => count - before[index])).toEqual(
      reducedPolling ? [1, 1, 1] : [7, 1, 6],
    );
    // A paused tab's catch-up on being shown is a focus refresh; a tick that keeps running is a poll.
    expect(statusTasks).toEqual([reducedPolling ? "focus_refresh" : "poll"]);
    const caughtUp = counts();
    statusTasks.length = 0;
    await act(async () => {
      await advanceWithHeartbeats(() => sinks.at(-1)!, 60_000);
    });
    expect(counts().map((count, index) => count - caughtUp[index])).toEqual([6, 1, 6]);
    expect(statusTasks).toEqual(["poll"]);
  };
  it.each([true, false])(
    "uses the hidden-tab polling policy with reduced_ui_polling=%s",
    (reducedPolling) => exerciseHiddenPolling(reducedPolling, false),
  );

  it("reopens the stream after a transport drop, then stops on [DONE]", async () => {
    seedSession("conv_loop", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_loop", abortController: controller });

    const loop = startStreamPump("conv_loop", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(sinks).toHaveLength(1);

    // Drop without [DONE] → the loop re-subscribes instantly (no backoff
    // after a healthy connection). Exactly one new open; if 1, reconnect
    // never fired; if >2, it spun.
    sinks[0]!.error();
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);

    // A deliberate [DONE] close ends the loop — no further reopen.
    const last = sinks[sinks.length - 1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await vi.advanceTimersByTimeAsync(6000);
    const afterDone = sinks.length;
    await vi.advanceTimersByTimeAsync(12000);
    expect(sinks.length).toBe(afterDone);

    controller.abort();
    await loop;
  });

  it("waits out an open rate-limit window before reopening after a healthy stream drops", async () => {
    seedSession("conv_limited_drop", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_limited_drop", abortController: controller });
    onTestFinished(resetRateLimitWindowForTests);

    const loop = startStreamPump("conv_limited_drop", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(sinks).toHaveLength(1);

    // Another request is refused with Retry-After: 10, then the healthy stream drops.
    noteRateLimited(10_000);
    sinks[0]!.error();
    await vi.advanceTimersByTimeAsync(9_000);
    expect(sinks).toHaveLength(1);
    // The wait is the window's remainder plus up to 25% jitter.
    await vi.advanceTimersByTimeAsync(4_000);
    expect(sinks).toHaveLength(2);

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("marks native preview interrupted during a dropped stream and clears after replay", async () => {
    seedSession("conv_preview_notice", []);
    const sinks: StreamSink[] = [];
    let permitReconnect = false;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        if (sinks.length > 0 && !permitReconnect)
          return mockResponse({}, { ok: false, status: 503 });
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_preview_notice",
      abortController: controller,
      isNativeTerminalSession: true,
    });
    const loop = startStreamPump("conv_preview_notice", controller, setState, getState);
    const preview = () =>
      useChatStore
        .getState()
        .blocks.find((b): b is TextDone => b.type === "text_done" && b.ctx.itemId === "live:m1");
    await vi.advanceTimersByTimeAsync(1);
    sinks[0]!.push(sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "Hi" }));
    await vi.advanceTimersByTimeAsync(20);
    expect(preview()?.previewInterrupted).toBeUndefined();

    sinks[0]!.error();
    await vi.advanceTimersByTimeAsync(20);
    expect(preview()?.previewInterrupted).toBe(true);
    permitReconnect = true;
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);
    sinks[1]!.push(sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "Hi" }));
    await vi.advanceTimersByTimeAsync(20);
    expect(preview()?.previewInterrupted).toBeUndefined();

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("reopens a stream once it reaches the max age, before the ingress cap", async () => {
    seedSession("conv_max_age", []);
    // Like the real fetch, aborting the attempt severs the body read.
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_max_age", abortController: controller });

    const loop = startStreamPump("conv_max_age", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(sinks).toHaveLength(1);

    await advanceWithHeartbeats(sinks[0]!, SSE_MAX_STREAM_AGE_MS - 15_000);
    expect(sinks).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(15_001);
    expect(sinks).toHaveLength(2);

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("reopens after a clean server-shutdown EOF without [DONE]", async () => {
    seedSession("conv_server_restart", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_server_restart", abortController: controller });

    const loop = startStreamPump("conv_server_restart", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(sinks).toHaveLength(1);

    sinks[0]!.close();
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("stretches failed reopens while the page is hidden and reopens once visible", async () => {
    seedSession("conv_hidden_backoff", []);
    const sinks: StreamSink[] = [];
    let openAttempts = 0;
    let serverUp = true;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        openAttempts += 1;
        if (!serverUp) return mockResponse({}, { ok: false, status: 503 });
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const setPageHidden = (hidden: boolean): void => {
      Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
      document.dispatchEvent(new Event("visibilitychange"));
    };
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_hidden_backoff", abortController: controller });

    const loop = startStreamPump("conv_hidden_backoff", controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      expect(openAttempts).toBe(1);

      // Backgrounded, then the server goes away: the instant reopen after a
      // healthy drop is refused, and the retries after it wait the hidden
      // cadence instead of the visible 5 s ramp.
      setPageHidden(true);
      serverUp = false;
      sinks[0]!.error();
      await vi.advanceTimersByTimeAsync(6_000);
      expect(openAttempts).toBe(2);
      await vi.advanceTimersByTimeAsync(20_000);
      expect(openAttempts).toBe(2);

      // Back in the foreground the stretched wait ends within a first-retry delay.
      serverUp = true;
      setPageHidden(false);
      await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS);
      expect(openAttempts).toBe(3);
      expect(sinks).toHaveLength(2);

      sinks[1]!.push("data: [DONE]\n\n");
      sinks[1]!.close();
      await vi.advanceTimersByTimeAsync(20);
    } finally {
      // Restore visibility through the event too, so the presence tracker's
      // hidden state cannot leak into later tests if this one fails.
      Reflect.deleteProperty(document, "hidden");
      document.dispatchEvent(new Event("visibilitychange"));
      controller.abort();
      await loop;
    }
  });

  it("preserves native streamed text across a server process restart", async () => {
    seedSession("conv_epoch_changed", []);
    const sinks = routeStreamOpens(["server-before", "server-after"]);
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_epoch_changed", abortController: controller });

    const loop = startStreamPump("conv_epoch_changed", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    sinks[0]!.push(
      sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "before " }),
    );
    await vi.advanceTimersByTimeAsync(20);
    expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
      fullText: "before ",
    });

    sinks[0]!.close();
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);
    expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
      fullText: "before ",
    });
    sinks[1]!.push(
      sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "after" }),
    );
    await vi.advanceTimersByTimeAsync(20);
    expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
      fullText: "before after",
    });

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("keeps the old server's prefix through another reconnect on the new server", async () => {
    seedSession("conv_epoch_twice", []);
    const sinks = routeStreamOpens(["server-a", "server-b", "server-b"]);
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_epoch_twice", abortController: controller });

    const loop = startStreamPump("conv_epoch_twice", controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "before " }),
      );
      await vi.advanceTimersByTimeAsync(20);
      sinks[0]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(2);
      sinks[1]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "after " }),
      );
      await vi.advanceTimersByTimeAsync(20);
      sinks[1]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(3);
      // The server-b replay knows only the post-restart suffix, not server-a's prefix.
      sinks[2]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "after " }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
        fullText: "before after ",
      });
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("uses a conservative preview after a headerless hop between server epochs", async () => {
    seedSession("conv_epoch_unknown", []);
    const sinks = routeStreamOpens(["server-a", "", "server-b"]);
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_epoch_unknown",
      abortController: controller,
      isNativeTerminalSession: true,
    });
    const loop = startStreamPump("conv_epoch_unknown", controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "before " }),
      );
      await vi.advanceTimersByTimeAsync(20);
      sinks[0]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(2);
      sinks[1]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "after" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      sinks[1]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(3);
      sinks[2]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "after" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
        fullText: "after",
      });
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("replaces preserved preview when the final item committed during restart", async () => {
    seedSession("conv_epoch_completed", []);
    const sinks = routeStreamOpens(["server-before", "server-after"]);
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_epoch_completed", abortController: controller });

    const loop = startStreamPump("conv_epoch_completed", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    sinks[0]!.push(
      sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "before " }),
    );
    await vi.advanceTimersByTimeAsync(20);
    seedSessionItems("conv_epoch_completed", [
      assistantMessage("response_done", "before after", "m1"),
    ]);

    sinks[0]!.close();
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);
    expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === "live:m1")).toBe(false);
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toContain(
      "msg_response_done_asst",
    );

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("replaces native preview with cumulative replay on the same server", async () => {
    seedSession("conv_epoch_same", []);
    const sinks = routeStreamOpens(["same-server", "same-server"]);
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_epoch_same", abortController: controller });

    const loop = startStreamPump("conv_epoch_same", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    sinks[0]!.push(
      sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "before " }),
    );
    await vi.advanceTimersByTimeAsync(20);
    sinks[0]!.close();
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);
    expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === "live:m1")).toBe(false);
    sinks[1]!.push(
      sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "before after" }),
    );
    await vi.advanceTimersByTimeAsync(20);
    expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
      fullText: "before after",
    });

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("reopens a stale completed native turn when its running snapshot has the same id", async () => {
    seedSession("conv_stale_running", []);
    const sinks = routeStreamOpens(["server-a", "server-b"]);
    const normalFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/v1/sessions/conv_stale_running?") && (init?.method ?? "GET") === "GET") {
        return mockResponse({
          id: "conv_stale_running",
          agent_id: "agent_xyz",
          status: "running",
          active_response_id: "resp_same",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        });
      }
      return normalFetch(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_stale_running", {
      abortController: controller,
      sessionStatus: "running",
      isNativeTerminalSession: true,
      activeResponse: {
        responseId: "resp_same",
        state: "completed",
        error: null,
        completedAt: Date.now() - 60_000,
      },
    });
    const loop = startStreamPump("conv_stale_running", controller, bound.set, bound.get);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(2);
      expect(bound.get().activeResponse?.state).toBe("streaming");

      sinks[1]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "resumed" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(bound.get().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
        fullText: "resumed",
      });
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("shows native deltas when a restarted server lost the active response id", async () => {
    seedSession("conv_stale_no_id", []);
    const sinks = routeStreamOpens(["server-a", "server-b"]);
    const normalFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/v1/sessions/conv_stale_no_id?") && (init?.method ?? "GET") === "GET") {
        return mockResponse({
          id: "conv_stale_no_id",
          agent_id: "agent_xyz",
          status: "running",
          active_response_id: null,
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        });
      }
      return normalFetch(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_stale_no_id", {
      abortController: controller,
      sessionStatus: "running",
      isNativeTerminalSession: true,
      activeResponse: {
        responseId: "resp_same",
        state: "completed",
        error: null,
        completedAt: Date.now() - 60_000,
      },
    });
    const loop = startStreamPump("conv_stale_no_id", controller, bound.set, bound.get);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(2);
      expect(bound.get().sessionStatus).toBe("running");
      sinks[1]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 1, delta: "resumed" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(bound.get().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
        fullText: "resumed",
        ctx: { responseId: "live:m1" },
      });
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("still suppresses a stale native delta while the session is idle", async () => {
    seedSession("conv_stale_idle", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_stale_idle", {
      abortController: controller,
      sessionStatus: "idle",
      isNativeTerminalSession: true,
      activeResponse: {
        responseId: "resp_old",
        state: "completed",
        error: null,
        completedAt: Date.now() - 60_000,
      },
    });
    const loop = startStreamPump("conv_stale_idle", controller, bound.set, bound.get);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "old", index: 0, delta: "stale" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(bound.get().blocks.some((b) => b.ctx.itemId === "live:old")).toBe(false);
    } finally {
      controller.abort();
      sinks[0]!.push("data: [DONE]\n\n");
      sinks[0]!.close();
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("replaces an interrupted preview from a committed item missed during the gap", async () => {
    seedSession("conv_interrupted_gap", []);
    const sinks = routeStreamOpens(["old-server", "new-server"]);
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_interrupted_gap",
      abortController: controller,
      blocks: [],
      isNativeTerminalSession: true,
    });
    const loop = startStreamPump("conv_interrupted_gap", controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "partial " }),
      );
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 2, delta: "preview" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(useChatStore.getState().blocks.find((b) => b.ctx.itemId === "live:m1")).toMatchObject({
        previewInterrupted: true,
      });

      // The completed item was committed while the browser stream was down;
      // Claude does not put MessageDisplay's m1 ID in its transcript item.
      seedSessionItems("conv_interrupted_gap", [assistantMessage("resp_1", "canonical answer")]);
      sinks[0]!.close();
      await vi.advanceTimersByTimeAsync(6000);
      expect(sinks).toHaveLength(2);
      expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(["msg_resp_1_asst"]);

      sinks[1]!.push(
        sse("response.output_text.delta", { message_id: "m2", index: 0, delta: "new preview" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === "live:m2")).toBe(true);
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("retries a failed final-item backfill while an interrupted preview remains", async () => {
    seedSession("conv_interrupted_retry", []);
    const sinks = routeStreamOpens(["server-a", "server-b"]);
    const normalFetch = fetchMock.getMockImplementation()!;
    let itemAttempts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith("/v1/sessions/conv_interrupted_retry/items")) {
        itemAttempts += 1;
        if (itemAttempts === 1) return Promise.reject(new Error("temporary item outage"));
      }
      return normalFetch(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_interrupted_retry",
      abortController: controller,
      blocks: [],
      isNativeTerminalSession: true,
    });
    const loop = startStreamPump("conv_interrupted_retry", controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "partial " }),
      );
      sinks[0]!.push(
        sse("response.output_text.delta", { message_id: "m1", index: 2, delta: "preview" }),
      );
      await vi.advanceTimersByTimeAsync(20);
      seedSessionItems("conv_interrupted_retry", [assistantMessage("resp_1", "canonical answer")]);
      sinks[0]!.error();
      // The reconnect's first backfill attempt fails (itemAttempts === 1). The
      // post-reconnect catch-up burst (RECONNECT_STATUS_CATCHUP_DELAYS_MS, first
      // at 3s) re-reads status, which — with the interrupted preview still
      // present — retries the failed final-item backfill. So the canonical item
      // recovers within seconds rather than waiting out the 60s periodic
      // reconcile.
      await vi.advanceTimersByTimeAsync(6000);
      await drainAsync(2);
      expect(sinks).toHaveLength(2);
      expect(itemAttempts).toBe(2);
      expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(["msg_resp_1_asst"]);
      expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === "live:m1")).toBe(false);
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it("clears a stale 'running' via the reconnect catch-up burst, before the 60s reconcile", async () => {
    // Reproduces the mid-turn server-restart bug: the reconnect's immediate
    // reconcile reads a still-"running" snapshot (the restarted server hasn't
    // reprocessed the turn's completion yet), so the tab stays on "Working…".
    // The catch-up burst re-reads status a few seconds later — once the server
    // has settled to idle — and clears it, instead of stranding the tab until
    // the 60s periodic reconcile.
    seedSession("conv_catchup", [assistantMessage("resp_1", "answer")]);
    const sinks = routeStreamOpens(["server-a", "server-b"]);
    const normalFetch = fetchMock.getMockImplementation()!;
    let snapshotGets = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const path = url.split("?")[0]!;
      if (path === "/v1/sessions/conv_catchup" && (init?.method ?? "GET") === "GET") {
        snapshotGets += 1;
        // First read (the reconnect's own reconcile) still sees "running";
        // later reads (the catch-up burst) see the settled "idle".
        const status = snapshotGets <= 1 ? "running" : "idle";
        return Promise.resolve(
          mockResponse({
            id: "conv_catchup",
            agent_id: "agent_xyz",
            status,
            created_at: 0,
            items: sessionSnapshots.get("conv_catchup") ?? [],
            labels: {},
            pending_elicitations: [],
            pending_inputs: [],
            mcp_startup: null,
            terminal_pending: false,
          }),
        );
      }
      return normalFetch(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_catchup",
      abortController: controller,
      sessionStatus: "running",
      blocks: [],
    });
    const loop = startStreamPump("conv_catchup", controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      sinks[0]!.error();
      // Reconnect + its immediate reconcile read the still-"running" snapshot.
      await vi.advanceTimersByTimeAsync(50);
      await drainAsync(2);
      expect(useChatStore.getState().sessionStatus).toBe("running");
      // Catch-up burst (first tick at 3s) re-reads the now-"idle" snapshot —
      // well before the 60s periodic reconcile — and clears "Working…".
      await vi.advanceTimersByTimeAsync(3000);
      await drainAsync(2);
      expect(useChatStore.getState().sessionStatus).toBe("idle");
    } finally {
      controller.abort();
      const last = sinks[sinks.length - 1];
      if (last) {
        last.push("data: [DONE]\n\n");
        last.close();
      }
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });

  it.each([
    ["moved on", { stage: "provisioning", error: null }, null],
    ["settled", null, null],
    ["still asks", { stage: "action_required", error: null, details: "Sign in." }, "Sign in."],
  ] as const)(
    "a reconnect that finds the launch %s updates a dismissed warning",
    async (_label, snapshotStatus, dismissed) => {
      seedSession("conv_dismissed", []);
      const sinks = routeStreamOpens(["server-a", "server-b"]);
      const normalFetch = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const path = url.split("?")[0]!;
        if (path === "/v1/sessions/conv_dismissed" && (init?.method ?? "GET") === "GET") {
          return Promise.resolve(
            mockResponse({
              id: "conv_dismissed",
              agent_id: "agent_xyz",
              status: "idle",
              created_at: 0,
              items: [],
              labels: {},
              pending_elicitations: [],
              pending_inputs: [],
              mcp_startup: null,
              terminal_pending: false,
              sandbox_status: snapshotStatus,
            }),
          );
        }
        return normalFetch(input, init);
      });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: "conv_dismissed",
        abortController: controller,
        sandboxStatus: { stage: "action_required", error: null, details: "Sign in." },
        sandboxActionDismissed: "Sign in.",
      });
      const loop = startStreamPump("conv_dismissed", controller, setState, getState);
      try {
        await vi.advanceTimersByTimeAsync(1);
        sinks[0]!.error();
        // The reconnect reads the snapshot the missed stream events would have updated.
        await vi.advanceTimersByTimeAsync(50);
        await drainAsync(2);
        expect(useChatStore.getState().sandboxActionDismissed).toBe(dismissed);
      } finally {
        controller.abort();
        const last = sinks[sinks.length - 1];
        if (last) {
          last.push("data: [DONE]\n\n");
          last.close();
        }
        await vi.advanceTimersByTimeAsync(20);
        await loop;
      }
    },
  );

  it("suppresses delayed previews after snapshot-only completion recovery", async () => {
    seedSession("conv_native_tombstone", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_native_tombstone",
      abortController: controller,
      blocks: [],
      isNativeTerminalSession: true,
    });

    const loop = startStreamPump("conv_native_tombstone", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(sinks).toHaveLength(1);

    sinks[0]!.push(
      sse("response.output_text.delta", {
        delta: "stale preview",
        message_id: "message_1",
        index: 0,
        final: true,
      }),
    );
    await vi.advanceTimersByTimeAsync(20);
    expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toContain(
      "live:message_1",
    );

    seedSessionItems("conv_native_tombstone", [
      assistantMessage("response_1", "authoritative", "message_1"),
    ]);

    sinks[0]!.error();
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(2);
    expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toEqual([
      "msg_response_1_asst",
    ]);

    sinks[1]!.push(
      sse("response.output_text.delta", {
        delta: "late preview",
        message_id: "message_1",
        index: 0,
        final: true,
      }),
    );
    await vi.advanceTimersByTimeAsync(20);
    expect(
      useChatStore.getState().blocks.some((block) => block.ctx.itemId === "live:message_1"),
    ).toBe(false);

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await vi.advanceTimersByTimeAsync(20);
    controller.abort();
    await loop;
  });

  it("stops reconnecting (and clears the binding) when aborted after a drop", async () => {
    seedSession("conv_abrt3", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_abrt3", abortController: controller });

    const loop = startStreamPump("conv_abrt3", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(sinks).toHaveLength(1);

    sinks[0]!.error(); // drop → loop enters backoff
    controller.abort(); // user navigates away before the reconnect fires
    await vi.advanceTimersByTimeAsync(6000);
    await loop;

    expect(sinks).toHaveLength(1); // no reconnect after abort
    expect(useChatStore.getState().abortController).toBeNull();
  });

  it("surfaces one error across repeated 401 give-ups when the active response has no bubble", async () => {
    seedSession("conv_401_blank", []);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        return mockResponse({}, { ok: false, status: 401 });
      }
      return defaultFetchHandler(input, init);
    });
    useChatStore.setState({
      conversationId: "conv_401_blank",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_401_blank", state: "streaming", error: null },
    });

    const giveUp = async () => {
      const controller = new AbortController();
      useChatStore.setState({ abortController: controller });
      const loop = startStreamPump("conv_401_blank", controller, setState, getState);
      await vi.advanceTimersByTimeAsync(6_000);
      await loop;
    };
    await giveUp();
    await giveUp();

    const state = useChatStore.getState();
    expect(state.activeResponse).toMatchObject({
      responseId: "resp_401_blank",
      state: "failed",
      error: "stream unavailable (401)",
    });
    const errors = state.blocks.filter((block) => block.type === "error");
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({ code: "stream_unavailable" });
  });

  it("renders a 401 failure on an existing assistant bubble without a standalone error", async () => {
    const response = assistantMessage("resp_401_visible", "Partial reply");
    seedSession("conv_401_visible", [response]);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        return mockResponse({}, { ok: false, status: 401 });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_401_visible",
      abortController: controller,
      sessionStatus: "running",
      blocks: itemsToBlocks([response]),
      activeResponse: { responseId: "resp_401_visible", state: "streaming", error: null },
    });

    const loop = startStreamPump("conv_401_visible", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(6_000);
    await loop;

    const state = useChatStore.getState();
    expect(state.blocks.filter((block) => block.type === "error")).toHaveLength(0);
    expect(buildBubbles(state.blocks, state.activeResponse)).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          kind: "assistant",
          responseId: "resp_401_visible",
          lifecycle: "failed",
          error: "stream unavailable (401)",
        }),
      ]),
    );
  });

  // The stream and the API reads answer with the login page, but the sign-in probe
  // reads JSON. The 60 s give-up is then the fallback, and it shows the connection card.
  it("fails a streaming reply with one connection card after persistent login pages", async () => {
    const response = assistantMessage("resp_unavailable_visible", "Partial reply");
    seedSession("conv_unavailable_visible", [response]);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const isProbe = url.endsWith("/v1/me");
      return url.includes("/v1/") && !isProbe
        ? loginPageResponse()
        : defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_unavailable_visible",
      abortController: controller,
      sessionStatus: "running",
      blocks: itemsToBlocks([response]),
      activeResponse: { responseId: "resp_unavailable_visible", state: "streaming", error: null },
    });

    const loop = startStreamPump("conv_unavailable_visible", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(70_000);
    await loop;

    const state = useChatStore.getState();
    expect(state.blocks.filter((block) => block.type === "error")).toEqual([
      expect.objectContaining({
        code: "stream_unavailable",
        title: "The live connection to the assistant is unavailable",
        message: "Reload the page to reconnect.",
      }),
    ]);
    // The bubble carries no banner of its own, so the card is the only notice.
    expect(buildBubbles(state.blocks, state.activeResponse)).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          kind: "assistant",
          responseId: "resp_unavailable_visible",
          lifecycle: "failed",
          error: null,
        }),
      ]),
    );
  });

  it("gives up after exhausting the transient-404 retry cap", async () => {
    seedSession("conv_404", []);
    let opens = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        opens += 1;
        return mockResponse({}, { ok: false, status: 404 });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_404",
      abortController: controller,
      sessionStatus: "running",
    });

    const loop = startStreamPump("conv_404", controller, setState, getState);
    // Every open 404s, so each is retried with backoff until the cap is
    // exhausted; advance well past the worst-case cumulative backoff so the
    // loop has time to give up on its own.
    await vi.advanceTimersByTimeAsync(90_000);
    await loop;

    expect(opens).toBe(11); // 1 initial open + 10 retries, then gives up
    // Giving up on OUR stream says nothing about what the agent is doing, so
    // the session's own status is left alone — only the server may declare a
    // session failed. The dropped stream surfaces as offline liveness.
    expect(useChatStore.getState().sessionStatus).toBe("running");
    expect(useChatStore.getState().abortController).toBeNull();
  });

  it("rides out a handful of transient 404s (backend restart) without failing the session", async () => {
    seedSession("conv_404flap", []);
    const sinks: StreamSink[] = [];
    let opens = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        opens += 1;
        // A reverse proxy 404s the first few opens (backend mid-restart);
        // the next one succeeds once it's back.
        if (opens <= 3) return mockResponse({}, { ok: false, status: 404 });
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_404flap",
      abortController: controller,
      sessionStatus: "running",
    });

    const loop = startStreamPump("conv_404flap", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(20_000);

    expect(opens).toBe(4);
    expect(sinks).toHaveLength(1);
    // The 404s resolved well inside the cap — must not flip to failed.
    expect(useChatStore.getState().sessionStatus).toBe("running");

    sinks[0]!.push("data: [DONE]\n\n");
    sinks[0]!.close();
    await vi.advanceTimersByTimeAsync(1);
    await loop;
  });

  it("treats the first SUCCESSFUL open as initial (no reconcile) even after a failed open", async () => {
    seedSession("conv_failopen", []);
    const sinks: StreamSink[] = [];
    let opens = 0;
    let reconcileFetches = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        opens += 1;
        // First open fails transiently (500 → retry); the second succeeds.
        if (opens === 1) return mockResponse({}, { ok: false, status: 500 });
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      // reconcileOnReconnect is the only thing in startStreamPump that GETs
      // the session snapshot / items page; count those to detect it running.
      if (
        /\/v1\/sessions\/[^/]+\/items/.test(url) ||
        (/\/v1\/sessions\/[^/]+$/.test(url) && (init?.method ?? "GET") === "GET")
      ) {
        reconcileFetches += 1;
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_failopen", abortController: controller });

    const loop = startStreamPump("conv_failopen", controller, setState, getState);
    // First open 500s, backs off, second open succeeds.
    await vi.advanceTimersByTimeAsync(6000);
    expect(sinks).toHaveLength(1);
    // The recovered first connection is INITIAL, not a reconnect, so
    // reconcileOnReconnect must not have fired. If a failed open had been
    // mis-counted as a prior connection, this would be >= 1.
    expect(reconcileFetches).toBe(0);

    // Clean up: a [DONE] close ends the loop.
    sinks[0]!.push("data: [DONE]\n\n");
    sinks[0]!.close();
    await vi.advanceTimersByTimeAsync(1);
    await loop;
  });

  it("recycles a byte-silent stream via the stall guard and reconciles the gap", async () => {
    const preGap = [userMessage("stall_pre", "before the stall")];
    seedSession("conv_stall", preGap);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_stall",
      abortController: controller,
      blocks: itemsToBlocks(preGap),
    });

    const loop = startStreamPump("conv_stall", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // An item commits while the socket is half-open: no bytes, no close.
    const gapItem = userMessage("stall_gap", "committed during the stall");
    seedSessionItems("conv_stall", [...preGap, gapItem]);

    // Nothing arrives for the full stall window. The guard must declare
    // the transport dead and the loop must re-subscribe — a hung read
    // never ends on its own, so pre-guard this tab stayed frozen forever.
    await vi.advanceTimersByTimeAsync(SSE_STALL_TIMEOUT_MS + 1_000);
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // The reconnect reconciled the committed snapshot: the gap item is in.
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toContain(gapItem.id);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("acks an optimistic user bubble when reconnect backfills its committed item", async () => {
    const before = userMessage("ack_pre", "before the gap");
    seedSession("conv_reconnect_ack", [before]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_reconnect_ack",
      abortController: controller,
      blocks: itemsToBlocks([before]),
      pendingUserMessages: [
        {
          tempId: "pend_gap",
          content: [{ type: "input_text", text: "only once" }],
          posted: true,
        },
      ],
    });

    const loop = startStreamPump("conv_reconnect_ack", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    const committed = userMessage("ack_gap", "only once");
    const reply = assistantMessage("ack_gap", "the reply");
    seedSessionItems("conv_reconnect_ack", [before, committed, reply]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, committed.id, reply.id]);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  /** The card a send leaves when its POST gets no answer. */
  function unansweredSendCard(send: NonNullable<ErrorBlock["unansweredSend"]>): ErrorBlock {
    return {
      type: "error",
      ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: null },
      message: "Load failed",
      source: "",
      code: "",
      unansweredSend: send,
    };
  }

  // A restored failed-send draft reconciles against the snapshot too: its
  // `session_input_consumed` proof is never replayed after a reconnect.
  it("retracts an ack-lost restored draft and its card when the reconnect snapshot holds its item", async () => {
    const stableId = "c".repeat(32);
    const before = userMessage("draft_pre", "before the gap");
    seedSession("conv_draft_acklost", [before]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_draft_acklost",
      abortController: controller,
      blocks: [...itemsToBlocks([before]), unansweredSendCard({ stableId })],
      // The POST got no answer at all; the composer restored the text.
      restoredSendDraft: {
        conversationId: "conv_draft_acklost",
        stableId,
        text: "resend me",
        files: [],
        serverRefused: false,
        delivered: false,
      },
      pendingRetryStableId: stableId,
    });

    const loop = startStreamPump("conv_draft_acklost", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // The send had reached the server: its item committed under the stable id
    // while the socket was dead, so the consumed event fired into the void.
    seedSessionItems("conv_draft_acklost", [
      before,
      { ...userMessage("draft_gap", "resend me"), id: stableId },
    ]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const state = useChatStore.getState();
    expect(state.restoredSendDraft).toMatchObject({ stableId, delivered: true });
    expect(state.pendingRetryStableId).toBeNull();
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, stableId]);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps a server-refused restored draft when the snapshot holds its persisted item", async () => {
    const stableId = "d".repeat(32);
    const before = userMessage("refused_pre", "before the gap");
    seedSession("conv_draft_refused", [before]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_draft_refused",
      abortController: controller,
      blocks: itemsToBlocks([before]),
      // The server persisted the message but answered the POST with an error:
      // the runner never took it, so nothing is going to run it.
      restoredSendDraft: {
        conversationId: "conv_draft_refused",
        stableId,
        text: "resend me",
        files: [],
        serverRefused: true,
        delivered: false,
      },
      pendingRetryStableId: stableId,
    });

    const loop = startStreamPump("conv_draft_refused", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    seedSessionItems("conv_draft_refused", [
      before,
      { ...userMessage("refused_gap", "resend me"), id: stableId },
    ]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // The persisted item is history, not delivery: the text stays available to
    // resend, under the same id so the store dedupes it against that item.
    const state = useChatStore.getState();
    expect(state.restoredSendDraft).toMatchObject({ stableId, delivered: false });
    expect(state.pendingRetryStableId).toBe(stableId);
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, stableId]);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  /**
   * Serve `id`'s snapshot with a recorded runner rejection: the server records
   * it (naming `rejectedItemId` when it knows it) before answering the POST, so
   * it is there even when that answer never reached the client. `status` is
   * `failed` right after the rejection, or what a later send left behind.
   */
  function serveRunnerRejectedSnapshot(
    id: string,
    rejectedItemId?: string,
    status: "failed" | "running" = "failed",
  ): void {
    const routed = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (
        String(input).split("?")[0] === `/v1/sessions/${id}` &&
        (init?.method ?? "GET") === "GET"
      ) {
        return mockResponse({
          id,
          agent_id: "agent_xyz",
          status,
          created_at: 0,
          items: sessionSnapshots.get(id) ?? [],
          last_task_error: {
            code: "runner_rejected_event",
            message: "Runner rejected the message: busy",
            ...(rejectedItemId === undefined ? {} : { item_id: rejectedItemId }),
          },
        });
      }
      return routed(input, init);
    });
  }

  /**
   * Restore `stableId`'s draft in `id` as ack-lost (the POST got no answer, so
   * the client could not tell a lost refusal from a lost acknowledgement), then
   * reconnect to a runner-rejected snapshot holding the draft's item. Returns
   * the state right after reconciliation.
   */
  async function reconnectAfterRunnerRejection(
    id: string,
    stableId: string,
    rejectedItemId?: string,
    status: "failed" | "running" = "failed",
  ): Promise<ReturnType<typeof useChatStore.getState>> {
    const before = userMessage(`${id}_pre`, "before the gap");
    seedSession(id, [before]);
    const sinks = routeStreamOpens();
    serveRunnerRejectedSnapshot(id, rejectedItemId, status);
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: id,
      abortController: controller,
      blocks: itemsToBlocks([before]),
      restoredSendDraft: {
        conversationId: id,
        stableId,
        text: "resend me",
        files: [],
        serverRefused: false,
        delivered: false,
      },
      pendingRetryStableId: stableId,
    });

    const loop = startStreamPump(id, controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // The item is in the snapshot either way; what differs is which message
    // the recorded rejection names.
    seedSessionItems(id, [before, { ...userMessage(`${id}_gap`, "resend me"), id: stableId }]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);
    const state = useChatStore.getState();
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, stableId]);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
    return state;
  }

  it("marks a restored draft refused when the snapshot's rejection names its item", async () => {
    const stableId = "e".repeat(32);
    const state = await reconnectAfterRunnerRejection("conv_draft_rejected", stableId, stableId);

    // Not delivery evidence: the draft stays and is now known refused, so no
    // later snapshot can retract it either; the retry id is kept for the resend.
    expect(state.restoredSendDraft).toMatchObject({
      stableId,
      delivered: false,
      serverRefused: true,
    });
    expect(state.pendingRetryStableId).toBe(stableId);
  });

  it("treats an older server's unattributed runner rejection as refusing the draft", async () => {
    const stableId = "e".repeat(32);
    const state = await reconnectAfterRunnerRejection("conv_draft_rejected_old", stableId);

    // No item id to match against: the session-wide record stands for the draft.
    expect(state.restoredSendDraft).toMatchObject({
      stableId,
      delivered: false,
      serverRefused: true,
    });
    expect(state.pendingRetryStableId).toBe(stableId);
  });

  it("retracts a restored draft when the snapshot's rejection names another message", async () => {
    const stableId = "e".repeat(32);
    // Our send was delivered and only its acknowledgement lost; what the runner
    // rejected was a later message, say from another tab.
    const state = await reconnectAfterRunnerRejection(
      "conv_draft_other_rejected",
      stableId,
      "f".repeat(32),
    );

    expect(state.restoredSendDraft).toMatchObject({ stableId, delivered: true });
    expect(state.pendingRetryStableId).toBeNull();
  });

  it("retracts an unsettled send's card once a later snapshot holds its item", async () => {
    const id = "conv_card_unsettled";
    const stableId = "d".repeat(32);
    // The item was already shown when the POST died and its verdict fetch failed.
    const sent = { ...userMessage(`${id}_sent`, "resend me"), id: stableId };
    seedSession(id, [sent]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: id,
      abortController: controller,
      blocks: [...itemsToBlocks([sent]), unansweredSendCard({ stableId })],
    });

    const loop = startStreamPump(id, controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // The reconnect snapshot postdates the failure and records no rejection.
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual([stableId]);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps the failure card of a send the snapshot records the runner refusing", async () => {
    const id = "conv_card_rejected";
    const stableId = "e".repeat(32);
    const before = userMessage(`${id}_pre`, "before the gap");
    seedSession(id, [before]);
    const sinks = routeStreamOpens();
    serveRunnerRejectedSnapshot(id, stableId);
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: id,
      abortController: controller,
      blocks: [...itemsToBlocks([before]), unansweredSendCard({ stableId })],
    });

    const loop = startStreamPump(id, controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // The server persisted the message before the runner refused it.
    seedSessionItems(id, [before, { ...userMessage(`${id}_gap`, "resend me"), id: stableId }]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    expect(useChatStore.getState().blocks).toContainEqual(unansweredSendCard({ stableId }));

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps an attributed rejection in force after the session has moved on", async () => {
    const stableId = "e".repeat(32);
    // Another client's send has since taken the session to `running`; the
    // recorded rejection still names our item, and nothing has run it.
    const state = await reconnectAfterRunnerRejection(
      "conv_draft_rejected_running",
      stableId,
      stableId,
      "running",
    );

    expect(state.restoredSendDraft).toMatchObject({
      stableId,
      delivered: false,
      serverRefused: true,
    });
    expect(state.pendingRetryStableId).toBe(stableId);
  });

  it("lets an unattributed rejection lapse once the session is no longer failed", async () => {
    const stableId = "e".repeat(32);
    const state = await reconnectAfterRunnerRejection(
      "conv_draft_rejected_old_running",
      stableId,
      undefined,
      "running",
    );

    // With no item to match, an older server's session-wide record speaks only
    // while the session is still failed by it; afterwards the item is delivery.
    expect(state.restoredSendDraft).toMatchObject({ stableId, delivered: true });
    expect(state.pendingRetryStableId).toBeNull();
  });

  it("clears the MCP startup band when its settle event fired into the reconnect gap", async () => {
    seedSession("conv_mcp_gap", []);
    sessionMcpStartup.set("conv_mcp_gap", { safe: { status: "starting", error: null } });
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_mcp_gap",
      abortController: controller,
      // The band as the cold bind lit it from the pre-gap snapshot.
      mcpStartup: { safe: { status: "starting", error: null } },
    });

    const loop = startStreamPump("conv_mcp_gap", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // The round settles while the socket is down: the server evicts its
    // startup snapshot and the clearing `session.mcp_startup` event lands
    // in the dead socket — the reconnect snapshot is the only recovery.
    sessionMcpStartup.delete("conv_mcp_gap");
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    expect(useChatStore.getState().mcpStartup).toBeNull();

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps the MCP startup band across a reconnect while the round is still pending", async () => {
    const starting: Record<string, McpServerStartup> = {
      safe: { status: "starting", error: null },
    };
    seedSession("conv_mcp_live", []);
    sessionMcpStartup.set("conv_mcp_live", starting);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_mcp_live",
      abortController: controller,
      mcpStartup: starting,
    });

    const loop = startStreamPump("conv_mcp_live", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // Drop and reconnect with the round still in flight: the snapshot
    // still carries the starting map, so the band must survive.
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    expect(useChatStore.getState().mcpStartup).toEqual(starting);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps MCP startup dismissed on reconnect after assistant text has streamed", async () => {
    const starting: Record<string, McpServerStartup> = {
      safe: { status: "starting", error: null },
    };
    seedSession("conv_mcp_text", []);
    sessionMcpStartup.set("conv_mcp_text", starting);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_mcp_text",
      abortController: controller,
      mcpStartup: starting,
    });
    const loop = startStreamPump("conv_mcp_text", controller, setState, getState);
    await drainAsync();

    sinks[0]!.push(sse("response.output_text.delta", { message_id: "m1", delta: "Hello" }));
    await drainAsync();
    expect(useChatStore.getState().mcpStartup).toBeNull();
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);
    expect(useChatStore.getState().mcpStartup).toBeNull();

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps a heartbeat-alive stream connected across many stall windows", async () => {
    seedSession("conv_hb", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_hb", abortController: controller });

    const loop = startStreamPump("conv_hb", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // Several stall windows of wall clock, with a heartbeat inside each
    // one: the guard must keep re-arming rather than tripping.
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < 8; i += 1) {
      sinks[0]!.push(sse("session.heartbeat", {}));
      await vi.advanceTimersByTimeAsync(20_000);
    }
    /* oxlint-enable no-await-in-loop */
    expect(sinks).toHaveLength(1);

    sinks[0]!.push("data: [DONE]\n\n");
    sinks[0]!.close();
    await drainAsync(2);
    await loop;
  });

  it("reconciles status when a heartbeat-only stream misses the idle event", async () => {
    seedSession("conv_heartbeat_gap", []);
    const sink = pushableStream();
    let streamOpens = 0;
    let snapshotFetches = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_heartbeat_gap/stream") {
        streamOpens += 1;
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url.startsWith("/v1/sessions/conv_heartbeat_gap?") && (init?.method ?? "GET") === "GET") {
        snapshotFetches += 1;
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_heartbeat_gap", {
      abortController: controller,
      sessionStatus: "running",
      status: "idle",
      activeResponse: {
        responseId: "resp_done",
        state: "completed",
        error: null,
        completedAt: Date.now(),
      },
    });

    const loop = startStreamPump("conv_heartbeat_gap", controller, bound.set, bound.get);
    await drainAsync();
    expect(streamOpens).toBe(1);

    // The transport stays byte-active while the real idle edge is absent.
    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(streamOpens).toBe(1);
    expect(snapshotFetches).toBe(1);
    expect(bound.get().sessionStatus).toBe("idle");
    expect(useChatStore.getState().sessionStatus).toBe("idle");

    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("runs the active-session status reconcile tick as a poll host task", async () => {
    seedSession("conv_status_poll_host", []);
    const sink = pushableStream();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_status_poll_host/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const kinds: string[] = [];
    setOmnigentHostConfig({
      runBackgroundTask: (kind, task) => {
        kinds.push(kind);
        task();
      },
    });
    onTestFinished(() => setOmnigentHostConfig({}));
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_status_poll_host", {
      abortController: controller,
      sessionStatus: "running",
      status: "idle",
      activeResponse: {
        responseId: "resp_status_poll",
        state: "completed",
        error: null,
        completedAt: Date.now(),
      },
    });

    const loop = startStreamPump("conv_status_poll_host", controller, bound.set, bound.get);
    await drainAsync();
    expect(kinds).toEqual([]);

    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(kinds).toEqual(["poll"]);
    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("drops a waiting interrupt when a reconnect finds its turn ended", async () => {
    seedSession("conv_stop_gap", []);
    const sinks: ReturnType<typeof pushableStream>[] = [];
    let interrupts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_stop_gap/stream") {
        const sink = pushableStream();
        sinks.push(sink);
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url === "/v1/sessions/conv_stop_gap/events" && init?.method === "POST") {
        interrupts += 1;
        return Promise.resolve(
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
        );
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_stop_gap", {
      abortController: controller,
      sessionStatus: "running",
      status: "idle",
    });
    const loop = startStreamPump("conv_stop_gap", controller, bound.set, bound.get);
    await drainAsync();

    useChatStore.getState().stop();
    await drainAsync();
    expect(interrupts).toBe(1);
    // The stream drops, the turn ends in the gap, and the reconnect reads it idle.
    sinks[0]!.error();
    await vi.waitFor(() => expect(sinks.length).toBeGreaterThan(1), {
      timeout: 10_000,
      interval: 100,
    });
    await vi.waitFor(() => expect(bound.get().sessionStatus).toBe("idle"));
    expect(bound.get().stopRequested).toBe(false);
    const sentBeforeIdle = interrupts;
    // The next turn starts; the old interrupt's resends would still be due.
    bound.set({ sessionStatus: "running" });
    await advanceWithHeartbeats(sinks.at(-1)!, 40_000);
    await drainAsync();

    expect(interrupts).toBe(sentBeforeIdle);
    expect(bound.get().stopRequested).toBe(false);
    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("drops a waiting stop when a reconcile finds a later turn running", async () => {
    seedSession("conv_stop_later", []);
    const sink = pushableStream();
    let later = false;
    let interrupts = 0;
    let answerInterrupt: (response: Response) => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_stop_later/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url === "/v1/sessions/conv_stop_later/events" && init?.method === "POST") {
        interrupts += 1;
        return new Promise<Response>((resolve) => {
          answerInterrupt = resolve;
        });
      }
      if (url.startsWith("/v1/sessions/conv_stop_later?") && (init?.method ?? "GET") === "GET") {
        return (async () => {
          const snapshot = await (await defaultFetchHandler(input, init)).json();
          return mockResponse({
            ...snapshot,
            status: "running",
            active_response_id: later ? "resp_2" : "resp_1",
          });
        })();
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_stop_later", {
      abortController: controller,
      sessionStatus: "running",
      status: "idle",
      activeResponse: { responseId: "resp_1", state: "streaming", error: null },
    });
    const loop = startStreamPump("conv_stop_later", controller, bound.set, bound.get);
    await drainAsync();

    useChatStore.getState().stop();
    await drainAsync();
    expect(interrupts).toBe(1);
    // Another client's turn replaces the stopped one; this stream carries none of its edges.
    later = true;
    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS + 5_000);
    await drainAsync();
    expect(bound.get()).toMatchObject({
      stopRequested: false,
      activeResponse: { responseId: "resp_2", state: "streaming" },
    });
    // The old interrupt's late answer leaves the newer turn alone.
    answerInterrupt(mockResponse({ queued: false }));
    await drainAsync();

    expect(bound.get()).toMatchObject({
      sessionStatus: "running",
      activeResponse: { responseId: "resp_2", state: "streaming" },
    });
    expect(interrupts).toBe(1);
    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("drops a stop sent before its turn's id when a reconcile can't tell its turn", async () => {
    seedSession("conv_stop_unknown", []);
    const sink = pushableStream();
    let interrupts = 0;
    let answerInterrupt: (response: Response) => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_stop_unknown/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url === "/v1/sessions/conv_stop_unknown/events" && init?.method === "POST") {
        interrupts += 1;
        return new Promise<Response>((resolve) => {
          answerInterrupt = resolve;
        });
      }
      if (url.startsWith("/v1/sessions/conv_stop_unknown?") && (init?.method ?? "GET") === "GET") {
        return (async () => {
          const snapshot = await (await defaultFetchHandler(input, init)).json();
          return mockResponse({
            ...snapshot,
            status: "running",
            active_response_id: "resp_2",
          });
        })();
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_stop_unknown", {
      abortController: controller,
      // Just sent: no response id yet, and this stream will miss the turn's edges.
      sessionStatus: "idle",
      status: "streaming",
      activeResponse: null,
    });
    const loop = startStreamPump("conv_stop_unknown", controller, bound.set, bound.get);
    await drainAsync();

    const noticed = vi.spyOn(toast, "info");
    onTestFinished(() => noticed.mockRestore());
    useChatStore.getState().stop();
    await drainAsync();
    expect(interrupts).toBe(1);
    // The snapshot names a running turn this tab can't match to the stop.
    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS + 5_000);
    await drainAsync();
    expect(bound.get()).toMatchObject({
      stopRequested: false,
      activeResponse: { responseId: "resp_2", state: "streaming" },
    });
    // It gives the turn back, saying the stop may not have landed rather than that it failed.
    expect(noticed).toHaveBeenCalledWith(
      "Couldn't confirm the stop reached the agent. If it's still working, press Interrupt again.",
    );
    // The old interrupt's late answer leaves the newer turn alone.
    answerInterrupt(mockResponse({ queued: false }));
    await drainAsync();

    expect(bound.get()).toMatchObject({
      sessionStatus: "running",
      activeResponse: { responseId: "resp_2", state: "streaming" },
    });
    expect(interrupts).toBe(1);
    controller.abort();
    await drainAsync(2);
    await loop;
  });

  /**
   * Bind `id` with `state` behind a pumped stream whose first open connects and whose reopens
   * hang, answering status snapshots as running on `snapshotResponseId`. Each interrupt is
   * refused with a 429, or, with `hangStops`, left unanswered.
   */
  async function pumpRefusedStop(
    id: string,
    state: Parameters<typeof bindConversationForTest>[1],
    snapshotResponseId: string | null,
    { hangStops = false } = {},
  ) {
    seedSession(id, []);
    const sinks: StreamSink[] = [];
    const seen = { interrupts: 0 };
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === `/v1/sessions/${id}/stream`) {
        if (sinks.length > 0) {
          return new Promise<Response>((_, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("aborted", "AbortError")),
            );
          });
        }
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url === `/v1/sessions/${id}/events` && init?.method === "POST") {
        seen.interrupts += 1;
        if (hangStops) return new Promise<Response>(() => {});
        return Promise.resolve(
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
        );
      }
      if (url.startsWith(`/v1/sessions/${id}?`) && (init?.method ?? "GET") === "GET") {
        return (async () => {
          const snapshot = await (await defaultFetchHandler(input, init)).json();
          return mockResponse({
            ...snapshot,
            status: "running",
            active_response_id: snapshotResponseId,
          });
        })();
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest(id, { abortController: controller, ...state });
    const loop = startStreamPump(id, controller, bound.set, bound.get);
    await drainAsync();
    const noticed = vi.spyOn(toast, "info");
    onTestFinished(() => noticed.mockRestore());
    const finish = async () => {
      controller.abort();
      sinks[0]?.error(new DOMException("aborted", "AbortError"));
      await drainAsync(2);
      await loop;
    };
    return { bound, sinks, seen, noticed, finish };
  }

  const UNCONFIRMED_STOP =
    "Couldn't confirm the stop reached the agent. If it's still working, press Interrupt again.";

  it("drops a waiting stop, saying so, once its stream drops", async () => {
    const { bound, sinks, seen, noticed, finish } = await pumpRefusedStop(
      "conv_stop_drop",
      {
        sessionStatus: "running",
        status: "streaming",
        activeResponse: { responseId: "resp_1", state: "streaming", error: null },
      },
      "resp_1",
    );

    useChatStore.getState().stop();
    await drainAsync();
    expect(seen.interrupts).toBe(1);
    // The stream drops and can't reopen before the stop's resend is due.
    sinks[0]!.close();
    await drainAsync(2);
    await vi.advanceTimersByTimeAsync(10_000);

    expect(seen.interrupts).toBe(1);
    expect(bound.get().stopRequested).toBe(false);
    expect(noticed).toHaveBeenCalledWith(UNCONFIRMED_STOP);
    await finish();
  });

  it("drops a waiting stop, saying so, when its stream ends for good", async () => {
    const { bound, seen, noticed, finish } = await pumpRefusedStop(
      "conv_stop_teardown",
      {
        sessionStatus: "running",
        status: "streaming",
        activeResponse: { responseId: "resp_1", state: "streaming", error: null },
      },
      "resp_1",
    );

    useChatStore.getState().stop();
    await drainAsync();
    expect(seen.interrupts).toBe(1);
    // The entry stays, but its stream is torn down (a rebind, say) before the resend is due.
    await finish();
    await vi.advanceTimersByTimeAsync(10_000);

    expect(seen.interrupts).toBe(1);
    expect(bound.get().stopRequested).toBe(false);
    expect(noticed).toHaveBeenCalledWith(UNCONFIRMED_STOP);
  });

  it("drops a known turn's waiting stop when a reconcile names no running turn", async () => {
    const { bound, sinks, seen, noticed, finish } = await pumpRefusedStop(
      "conv_stop_unnamed",
      {
        sessionStatus: "running",
        status: "streaming",
        activeResponse: { responseId: "resp_1", state: "streaming", error: null },
      },
      null,
      { hangStops: true },
    );

    useChatStore.getState().stop();
    await drainAsync();
    expect(seen.interrupts).toBe(1);
    // The snapshot says running but names no turn, so it can't confirm the stop's.
    await advanceWithHeartbeats(sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS + 5_000);
    await drainAsync();

    expect(bound.get().stopRequested).toBe(false);
    expect(noticed).toHaveBeenCalledWith(UNCONFIRMED_STOP);
    await finish();
  });

  it("ties a stop pressed before its turn's id to the id its response start names", async () => {
    const { bound, sinks, seen, noticed, finish } = await pumpRefusedStop(
      "conv_stop_sdk",
      // Just sent: no response id yet.
      { sessionStatus: "idle", status: "streaming", activeResponse: null },
      "resp_sdk",
      { hangStops: true },
    );

    useChatStore.getState().stop();
    await drainAsync();
    expect(seen.interrupts).toBe(1);
    // The turn's id arrives with its response, not a status edge.
    sinks[0]!.push(sse("response.created", { id: "resp_sdk", status: "in_progress", output: [] }));
    await drainAsync();
    // A reconcile naming that same turn keeps the stop.
    await advanceWithHeartbeats(sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS + 5_000);
    await drainAsync();

    expect(bound.get().stopRequested).toBe(true);
    expect(noticed).not.toHaveBeenCalled();
    await finish();
  });

  it("drops a waiting stop when its conversation is disposed", async () => {
    let interrupts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_stop_evicted/events" && init?.method === "POST") {
        interrupts += 1;
        return Promise.resolve(
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
        );
      }
      return defaultFetchHandler(input, init);
    });
    bindConversationForTest("conv_stop_evicted", {
      sessionStatus: "running",
      status: "idle",
      activeResponse: { responseId: "resp_1", state: "streaming", error: null },
    });

    useChatStore.getState().stop();
    await vi.waitFor(() => expect(interrupts).toBe(1));
    // Evicted under stream-slot pressure, the conversation can't see a later turn.
    conversationRegistry.release("conv_stop_evicted");
    await vi.advanceTimersByTimeAsync(10_000);

    expect(interrupts).toBe(1);
  });

  /**
   * Pump a native conversation mid-turn on `resp_live` with one posted send,
   * over fresh stream sinks, answering status snapshots with `snapshotStatus`,
   * `pendingInputs` and `snapshotFields`, and failing each item read whose URL `itemsDown` accepts.
   */
  async function startMissedEventPump(
    id: string,
    snapshotStatus: string,
    {
      pendingInputs = [] as unknown[],
      itemsDown = (_url: string): boolean | Promise<boolean> => false,
      snapshotFields = {} as Record<string, unknown>,
    } = {},
  ) {
    const before = userMessage(`${id}_pre`, "before the gap");
    seedSession(id, [before]);
    const sinks: StreamSink[] = [];
    let itemFetches = 0;
    let snapshotFetches = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.startsWith(`/v1/sessions/${id}/items`)) {
        itemFetches += 1;
        if (await itemsDown(url)) {
          return mockResponse({ error: "unavailable" }, { ok: false, status: 503 });
        }
      }
      if (url === `/v1/sessions/${id}/stream`) {
        const sink = pushableStream();
        sinks.push(sink);
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url.startsWith(`/v1/sessions/${id}?`) && (init?.method ?? "GET") === "GET") {
        snapshotFetches += 1;
        return mockResponse({
          id,
          agent_id: "agent_xyz",
          status: snapshotStatus,
          active_response_id: "resp_live",
          created_at: 0,
          labels: {},
          pending_inputs: pendingInputs,
          ...snapshotFields,
        });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest(id, {
      abortController: controller,
      isNativeTerminalSession: true,
      sessionStatus: "running",
      status: "streaming",
      activeResponse: { responseId: "resp_live", state: "streaming", error: null },
      blocks: itemsToBlocks([before]),
      pendingUserMessages: [
        {
          tempId: "temp_mid_turn",
          content: [{ type: "input_text", text: "restore the old format" }],
          posted: true,
          pendingId: "pending_mid_turn",
          sentMidTurn: true,
        },
      ],
    });
    const loop = startStreamPump(id, controller, bound.set, bound.get);
    await drainAsync();
    expect(sinks).toHaveLength(1);
    return {
      before,
      sinks,
      bound,
      itemFetches: () => itemFetches,
      snapshotFetches: () => snapshotFetches,
      stop: async () => {
        controller.abort();
        await drainAsync(2);
        await loop;
      },
    };
  }

  /** Hold every send POST for `id` until the returned release runs. */
  function holdSendPosts(id: string): () => void {
    const route = fetchMock.getMockImplementation()!;
    let release!: () => void;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === `/v1/sessions/${id}/events` && init?.method === "POST") await held;
      return route(input, init);
    });
    return release;
  }

  it("backfills a reply and clears a consumed send a heartbeat-only stream missed", async () => {
    const pump = await startMissedEventPump("conv_missed_reply", "running");
    // The agent read the queued send and replied; no event reached this stream.
    const consumed = userMessage("resp_live", "restore the old format");
    const reply = assistantMessage("resp_live", "Restoring the previous layout");
    seedSessionItems("conv_missed_reply", [pump.before, consumed, reply]);

    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([
      pump.before.id,
      consumed.id,
      reply.id,
    ]);
    expect(pump.bound.get().pendingUserMessages).toEqual([]);
    expect(pump.bound.get().activeResponse).toMatchObject({
      responseId: "resp_live",
      state: "streaming",
    });
    expect(pump.sinks).toHaveLength(2);

    await pump.stop();
  });

  it("recycles the stream once for a send the snapshot no longer lists", async () => {
    const pump = await startMissedEventPump("conv_forgotten_send", "running");

    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.sinks).toHaveLength(2);

    // Nothing committed, so the bubble stays; a later tick must not recycle again.
    await advanceWithHeartbeats(pump.sinks[1]!, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.sinks).toHaveLength(2);
    expect(pump.bound.get().pendingUserMessages.map((p) => p.pendingId)).toEqual([
      "pending_mid_turn",
    ]);

    await pump.stop();
  });

  it("keeps the stream and a send the snapshot still queues", async () => {
    const pump = await startMissedEventPump("conv_still_queued", "running", {
      pendingInputs: [
        {
          pending_id: "pending_mid_turn",
          content: [{ type: "input_text", text: "restore the old format" }],
        },
      ],
    });

    await advanceWithHeartbeats(pump.sinks[0]!, 3 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.sinks).toHaveLength(1);
    expect(pump.bound.get().pendingUserMessages.map((p) => p.pendingId)).toEqual([
      "pending_mid_turn",
    ]);
    expect(pump.bound.get().activeResponse?.state).toBe("streaming");

    await pump.stop();
  });

  it("keeps the stream when it delivers the consumed send during the status read", async () => {
    const id = "conv_consumed_mid_read";
    const pump = await startMissedEventPump(id, "running");
    const releaseSnapshot = holdNextSessionSnapshot(id);
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(pump.snapshotFetches()).toBe(1);

    pump.sinks[0]!.push(
      sse("session.input.consumed", {
        data: {
          item_id: "item_mid_turn",
          type: "message",
          data: { role: "user", content: [{ type: "input_text", text: "restore the old format" }] },
          cleared_pending_id: "pending_mid_turn",
        },
      }),
    );
    await drainAsync();
    releaseSnapshot();
    await drainAsync();

    expect(pump.bound.get().pendingUserMessages).toEqual([]);
    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([
      pump.before.id,
      "item_mid_turn",
    ]);
    expect(pump.bound.get().activeResponse).toMatchObject({
      responseId: "resp_live",
      state: "streaming",
    });
    expect(pump.sinks).toHaveLength(1);

    await pump.stop();
  });

  it("keeps the stream when the send settles during the status read", async () => {
    const id = "conv_settled_mid_read";
    const pump = await startMissedEventPump(id, "running");
    const releaseSnapshot = holdNextSessionSnapshot(id);
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(pump.snapshotFetches()).toBe(1);
    const itemFetches = pump.itemFetches();

    // Settle only the send; every field the status read guards stays unchanged.
    pump.bound.set({ pendingUserMessages: [] });
    releaseSnapshot();
    await drainAsync();

    expect(pump.sinks).toHaveLength(1);
    expect(pump.itemFetches()).toBe(itemFetches);
    expect(pump.bound.get().activeResponse).toMatchObject({
      responseId: "resp_live",
      state: "streaming",
    });

    await pump.stop();
  });

  it("keeps the stream when the snapshot shows the turn waiting on background work", async () => {
    const id = "conv_snapshot_waiting";
    const pump = await startMissedEventPump(id, "waiting");
    pump.bound.set({ pendingUserMessages: [] });

    await advanceWithHeartbeats(pump.sinks[0]!, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.sinks).toHaveLength(1);
    expect(pump.bound.get().sessionStatus).toBe("waiting");

    await pump.stop();
  });

  it.each([
    ["idle", "completed"],
    ["failed", "failed"],
  ] as const)(
    "backfills the reply of a turn whose %s end a heartbeat-only stream missed",
    async (snapshotStatus, responseState) => {
      const id = `conv_missed_end_${snapshotStatus}`;
      const pump = await startMissedEventPump(id, snapshotStatus);
      pump.bound.set({ pendingUserMessages: [] });
      const reply = assistantMessage("resp_live", "It's published now");
      seedSessionItems(id, [pump.before, reply]);

      await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
      await drainAsync();

      expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, reply.id]);
      expect(pump.bound.get().sessionStatus).toBe(snapshotStatus);
      expect(pump.bound.get().activeResponse?.state).toBe(responseState);
      expect(pump.bound.get().status).toBe("idle");
      expect(pump.sinks).toHaveLength(2);

      await pump.stop();
    },
  );

  it("backfills a terminal turn a heartbeat-only stream missed while the tab was idle", async () => {
    const id = "conv_missed_terminal_turn";
    const pump = await startMissedEventPump(id, "idle", {
      snapshotFields: { active_response_id: null, updated_at: 1_000_105 },
    });
    pump.bound.set({
      pendingUserMessages: [],
      sessionStatus: "idle",
      status: "idle",
      activeResponse: { responseId: "resp_live", state: "completed", error: null },
    });
    const prompt = { ...userMessage("resp_tui", "typed in the terminal"), created_at: 1_000_100 };
    const reply = {
      ...assistantMessage("resp_tui", "Answered in the terminal"),
      created_at: 1_000_103,
    };
    seedSessionItems(id, [pump.before, prompt, reply]);

    await advanceWithHeartbeats(
      () => pump.sinks.at(-1)!,
      2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS,
    );
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([
      pump.before.id,
      prompt.id,
      reply.id,
    ]);
    expect(pump.bound.get().status).toBe("idle");

    await pump.stop();
  });

  /** Pump an idle native chat whose one rendered item committed at epoch second 1_000_100. */
  async function startIdleCommittedPump(
    id: string,
    snapshotFields: Record<string, unknown>,
    itemsDown?: () => boolean | Promise<boolean>,
  ) {
    const pump = await startMissedEventPump(id, "idle", { snapshotFields, itemsDown });
    pump.bound.set({
      blocks: itemsToBlocks([{ ...pump.before, created_at: 1_000_100 }]),
      pendingUserMessages: [],
      sessionStatus: "idle",
      status: "idle",
      activeResponse: { responseId: "resp_live", state: "completed", error: null },
    });
    return pump;
  }

  it("backfills a committed write the stream missed until a backfill lands, keeping the stream", async () => {
    const id = "conv_missed_write_once";
    const snapshotFields: Record<string, unknown> = {
      active_response_id: null,
      updated_at: 1_000_100,
    };
    let itemsHeld: Promise<boolean> | null = null;
    let releaseItems!: () => void;
    const pump = await startIdleCommittedPump(id, snapshotFields, () => itemsHeld ?? false);
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(pump.itemFetches()).toBe(0);

    const prompt = { ...userMessage("resp_tui", "typed in the terminal"), created_at: 1_000_110 };
    Object.assign(snapshotFields, { updated_at: 1_000_110, last_total_tokens: 4321 });
    seedSessionItems(id, [pump.before, prompt]);
    itemsHeld = new Promise<boolean>((resolve) => {
      releaseItems = () => resolve(false);
    });
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(pump.bound.get().tokensUsed).toBe(4321);
    // A window reset during the read discards this backfill.
    pump.bound.set({ historyGeneration: pump.bound.get().historyGeneration + 1 });
    itemsHeld = null;
    releaseItems();
    await drainAsync();
    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id]);

    await advanceWithHeartbeats(pump.sinks[0]!, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, prompt.id]);
    expect(pump.itemFetches()).toBe(2);
    expect(pump.sinks).toHaveLength(1);
    await pump.stop();
  });

  it.each([
    ["the stream delivered events since the last read", { updated_at: 1_000_100 }, true],
    ["the server omits updated_at", {}, false],
  ])("keeps an idle chat's stream without a backfill when %s", async (_case, initial, delivers) => {
    const id = "conv_no_missed_write";
    const snapshotFields: Record<string, unknown> = { active_response_id: null, ...initial };
    const pump = await startIdleCommittedPump(id, snapshotFields);
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);

    if (delivers) {
      snapshotFields.updated_at = 1_000_110;
      pump.sinks[0]!.push(sse("session.status", { conversation_id: id, status: "idle" }));
      await drainAsync();
    }
    await advanceWithHeartbeats(pump.sinks[0]!, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.snapshotFetches()).toBe(3);
    expect(pump.itemFetches()).toBe(0);
    expect(pump.sinks).toHaveLength(1);
    await pump.stop();
  });

  it("backfills terminal items on the switch to Chat, then a reply the stream misses", async () => {
    const id = "conv_switch_to_chat";
    const snapshotFields: Record<string, unknown> = {
      active_response_id: null,
      updated_at: 1_000_100,
    };
    const pump = await startIdleCommittedPump(id, snapshotFields);
    pump.sinks[0]!.push(sse("session.status", { conversation_id: id, status: "idle" }));
    await drainAsync();
    const releaseSnapshot = holdNextSessionSnapshot(id, { servedOnRelease: true });

    reconcileCommittedItems(id);
    await drainAsync();
    // The prompt commits after the switch, before the server answers its snapshot read.
    const prompt = { ...userMessage("resp_tui", "typed in the terminal"), created_at: 1_000_105 };
    snapshotFields.updated_at = 1_000_105;
    seedSessionItems(id, [pump.before, prompt]);
    releaseSnapshot();
    await drainAsync();
    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, prompt.id]);

    const reply = {
      ...assistantMessage("resp_tui", "Answered in the terminal"),
      created_at: 1_000_110,
    };
    snapshotFields.updated_at = 1_000_110;
    seedSessionItems(id, [pump.before, prompt, reply]);
    await advanceWithHeartbeats(pump.sinks[0]!, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([
      pump.before.id,
      prompt.id,
      reply.id,
    ]);
    expect(pump.itemFetches()).toBe(2);
    expect(pump.sinks).toHaveLength(1);
    await pump.stop();
  });

  it("runs the switch-to-Chat backfill after the status reconcile already reading", async () => {
    const id = "conv_switch_mid_reconcile";
    const snapshotFields: Record<string, unknown> = {
      active_response_id: null,
      updated_at: 1_000_100,
    };
    const pump = await startIdleCommittedPump(id, snapshotFields);
    pump.sinks[0]!.push(sse("session.status", { conversation_id: id, status: "idle" }));
    await drainAsync();
    const releaseSnapshot = holdNextSessionSnapshot(id);
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(pump.snapshotFetches()).toBe(1);
    const prompt = { ...userMessage("resp_tui", "typed in the terminal"), created_at: 1_000_105 };
    snapshotFields.updated_at = 1_000_105;
    seedSessionItems(id, [pump.before, prompt]);

    reconcileCommittedItems(id);
    await drainAsync();
    expect(pump.snapshotFetches()).toBe(1);
    expect(pump.itemFetches()).toBe(0);

    releaseSnapshot();
    await drainAsync();
    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, prompt.id]);
    expect(pump.itemFetches()).toBe(1);
    expect(pump.sinks).toHaveLength(1);
    await pump.stop();
  });

  it("keeps a running turn's stream when a write without an event advances updated_at", async () => {
    const snapshotFields: Record<string, unknown> = { updated_at: 1_000_100 };
    const pump = await startMissedEventPump("conv_mid_turn_write", "running", { snapshotFields });
    pump.bound.set({ pendingUserMessages: [] });
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);

    snapshotFields.updated_at = 1_000_110;
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.snapshotFetches()).toBe(2);
    expect(pump.itemFetches()).toBe(0);
    expect(pump.sinks).toHaveLength(1);
    expect(pump.bound.get().activeResponse).toMatchObject({
      responseId: "resp_live",
      state: "streaming",
    });
    await pump.stop();
  });

  it("keeps a turn that starts while a missed turn end's reconnect reads history", async () => {
    const id = "conv_recycle_next_turn";
    let releaseItems!: (down: boolean) => void;
    const itemsHeld = new Promise<boolean>((resolve) => {
      releaseItems = resolve;
    });
    let itemsDown: () => boolean | Promise<boolean> = () => false;
    const pump = await startMissedEventPump(id, "idle", {
      itemsDown: () => itemsDown(),
      snapshotFields: { last_total_tokens: 4321 },
    });
    pump.bound.set({ pendingUserMessages: [], boundAgentId: "agent_xyz" });
    const reply = assistantMessage("resp_live", "It's published now");
    seedSessionItems(id, [pump.before, reply]);
    itemsDown = () => itemsHeld;

    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.sinks).toHaveLength(2);
    pump.sinks[1]!.push(
      sse("session.status", { conversation_id: id, status: "running", response_id: "resp_next" }),
    );
    await drainAsync();
    useChatStore.setState({
      queuedMessages: [
        { queueId: "q_follow_up", text: "then tag the release", conversationId: id },
      ],
    });
    releaseItems(false);
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, reply.id]);
    expect(pump.bound.get().activeResponse).toMatchObject({
      responseId: "resp_next",
      state: "streaming",
    });
    expect(pump.bound.get().status).toBe("streaming");
    expect(pump.bound.get().sessionStatus).toBe("running");
    expect(pump.bound.get().tokensUsed).toBe(4321);
    useChatStore.getState().maybeFlushQueuedHead();
    expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual(["q_follow_up"]);

    await pump.stop();
  });

  /** Fail item reads, then let the turn-end recycle and its catch-ups settle idle. */
  async function settleMissedEndWhileItemsDown(
    id: string,
    itemsDown: (url: string) => boolean | Promise<boolean>,
    gap: ConversationItem[] = [],
  ) {
    const pump = await startMissedEventPump(id, "idle", { itemsDown });
    pump.bound.set({ pendingUserMessages: [] });
    const reply = assistantMessage("resp_live", "It's published now");
    seedSessionItems(id, [pump.before, ...gap, reply]);
    const newestSink = () => pump.sinks.at(-1)!;

    await advanceWithHeartbeats(newestSink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.sinks).toHaveLength(2);

    await advanceWithHeartbeats(newestSink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS / 2);
    await drainAsync();
    expect(pump.bound.get().activeResponse?.state).toBe("completed");
    expect(pump.bound.get().status).toBe("idle");
    expect(pump.bound.get().sessionStatus).toBe("idle");
    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id]);
    expect(pump.sinks).toHaveLength(2);
    return { pump, reply, newestSink };
  }

  /** Advance until the owed backfill retry has started reading items. */
  async function advanceUntilRetryStarts(
    pump: Awaited<ReturnType<typeof startMissedEventPump>>,
    newestSink: () => StreamSink,
  ): Promise<void> {
    const fetchesBefore = pump.itemFetches();
    // Stop at the read so a held response is released well inside the read timeout.
    /* oxlint-disable no-await-in-loop */
    for (
      let elapsed = 0;
      pump.itemFetches() === fetchesBefore && elapsed < ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS;
      elapsed += 5_000
    ) {
      newestSink().push(sse("session.heartbeat", {}));
      await drainAsync(2);
      await vi.advanceTimersByTimeAsync(5_000);
      await drainAsync();
    }
    /* oxlint-enable no-await-in-loop */
    expect(pump.itemFetches()).toBeGreaterThan(fetchesBefore);
  }

  // A 30-item gap needs a backward page; 90 items outrun the page cap into a window rehydrate.
  it.each([
    ["every history read fails", 0, () => true],
    ["a backward history page fails", 30, (url: string) => url.includes("after=")],
    [
      "the window rehydrate fails",
      90,
      (url: string) => url.includes(`limit=${INITIAL_WINDOW_ITEMS}`),
    ],
    ["every history read goes unanswered", 0, () => new Promise<boolean>(() => {})],
  ])(
    "settles a missed turn end while %s, then backfills its reply once",
    async (_read, gapLength, readFails) => {
      let itemsDown = true;
      const gap = Array.from({ length: gapLength }, (_, i) => gapUser("missed", i));
      const { pump, reply, newestSink } = await settleMissedEndWhileItemsDown(
        `conv_missed_end_retry_${gapLength}`,
        (url) => itemsDown && readFails(url),
        gap,
      );
      const recovered = [pump.before, ...gap, reply].map((item) => item.id);

      itemsDown = false;
      await advanceWithHeartbeats(newestSink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
      await drainAsync();
      expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual(recovered);

      const fetchesAfterRecovery = pump.itemFetches();
      await advanceWithHeartbeats(newestSink, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
      await drainAsync();
      expect(pump.itemFetches()).toBe(fetchesAfterRecovery);
      expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual(recovered);
      expect(pump.sinks).toHaveLength(2);

      await pump.stop();
    },
  );

  it("reconnects after a drop that follows an unanswered reconnect history read", async () => {
    let itemsHang = true;
    const pump = await startMissedEventPump("conv_unanswered_backfill", "idle", {
      itemsDown: () => (itemsHang ? new Promise<boolean>(() => {}) : false),
    });
    pump.bound.set({ pendingUserMessages: [] });
    const newestSink = () => pump.sinks.at(-1)!;

    await advanceWithHeartbeats(newestSink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.sinks).toHaveLength(2);
    itemsHang = false;
    await advanceWithHeartbeats(newestSink, SESSION_READ_TIMEOUT_MS);

    pump.sinks[1]!.error();
    await vi.advanceTimersByTimeAsync(6_000);
    expect(pump.sinks).toHaveLength(3);

    await pump.stop();
  });

  it("settles a send latch from an ended snapshot only after its running edge arrived", async () => {
    const id = "conv_missed_latched_end";
    const pump = await startMissedEventPump(id, "idle");
    const latchedAt = Date.now();
    pump.bound.set({
      pendingUserMessages: [],
      activeResponse: null,
      sessionStatus: "idle",
      sendLatchedAt: latchedAt,
    });

    // No running edge yet, so the idle snapshot can predate the latched turn.
    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.bound.get().status).toBe("streaming");
    expect(pump.bound.get().sendLatchedAt).toBe(latchedAt);
    expect(pump.bound.get().sendLatchSeenRunning).toBeNull();
    expect(pump.sinks).toHaveLength(1);

    // The running edge named no response, so only the send latch shows the turn.
    pump.sinks[0]!.push(sse("session.status", { conversation_id: id, status: "running" }));
    await drainAsync();
    expect(pump.bound.get().sendLatchSeenRunning).toBe(latchedAt);
    const reply = assistantMessage("resp_live", "Done with the migration");
    seedSessionItems(id, [pump.before, reply]);

    await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, reply.id]);
    expect(pump.bound.get().status).toBe("idle");
    expect(pump.bound.get().sendLatchedAt).toBeNull();
    expect(pump.bound.get().sessionStatus).toBe("idle");
    expect(pump.sinks).toHaveLength(2);

    await pump.stop();
  });

  it("keeps a fresh send latch after the previous turn's idle edge was missed", async () => {
    const id = "conv_fresh_latch_after_missed_idle";
    const pump = await startMissedEventPump(id, "idle");
    const previousLatch = Date.now() - 1_000;
    pump.bound.set({
      pendingUserMessages: [],
      sendLatchedAt: previousLatch,
      sendLatchSeenRunning: previousLatch,
    });
    pump.sinks[0]!.push(
      sse("response.completed", { id: "resp_live", status: "completed", output: [] }),
    );
    await drainAsync();
    expect(pump.bound.get().status).toBe("idle");
    expect(pump.bound.get().sessionStatus).toBe("running");
    const releasePost = holdSendPosts(id);

    // A new latch in the previous latch's millisecond must not inherit its running edge.
    vi.setSystemTime(previousLatch);
    void useChatStore.getState().send("now update the changelog", "agent_xyz");
    await drainAsync();
    const latchedAt = pump.bound.get().sendLatchedAt;
    expect(latchedAt).toBe(previousLatch);
    await advanceWithHeartbeats(
      () => pump.sinks.at(-1)!,
      2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS,
    );
    await drainAsync();

    expect(pump.bound.get().status).toBe("streaming");
    expect(pump.bound.get().sendLatchedAt).toBe(latchedAt);
    expect(pump.sinks).toHaveLength(1);

    releasePost();
    await drainAsync();
    await pump.stop();
  });

  it.each([
    ["no earlier send latch", false],
    ["a seen send latch it replaces in the same millisecond", true],
  ] as const)(
    "keeps a send made while a reconnect reads a running snapshot, after %s",
    async (_, priorLatch) => {
      const id = `conv_send_during_reconnect_${priorLatch}`;
      let releaseItems!: (down: boolean) => void;
      const itemsHeld = new Promise<boolean>((resolve) => {
        releaseItems = resolve;
      });
      let itemsDown: () => boolean | Promise<boolean> = () => false;
      const pump = await startMissedEventPump(id, "running", { itemsDown: () => itemsDown() });
      const previousLatch = Date.now();
      if (priorLatch) {
        pump.bound.set({ sendLatchedAt: previousLatch, sendLatchSeenRunning: previousLatch });
      }
      const consumed = userMessage("resp_live", "restore the old format");
      const reply = assistantMessage("resp_live", "Restoring the previous layout");
      seedSessionItems(id, [pump.before, consumed, reply]);
      itemsDown = () => itemsHeld;
      await advanceWithHeartbeats(pump.sinks[0]!, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
      await drainAsync();
      expect(pump.sinks).toHaveLength(2);
      // The reopened stream ends the turn before its session idle edge arrives.
      pump.sinks[1]!.push(
        sse("response.completed", { id: "resp_live", status: "completed", output: [] }),
      );
      await drainAsync();
      expect(pump.bound.get().status).toBe("idle");
      const releasePost = holdSendPosts(id);
      if (priorLatch) vi.setSystemTime(previousLatch);
      void useChatStore.getState().send("now update the changelog", "agent_xyz");
      await drainAsync();
      const latchedAt = pump.bound.get().sendLatchedAt;
      expect(latchedAt).not.toBeNull();
      if (priorLatch) expect(latchedAt).toBe(previousLatch);

      releaseItems(false);
      await drainAsync();

      expect(pump.bound.get().blocks.flatMap((b) => b.ctx.itemId ?? [])).toEqual([
        pump.before.id,
        consumed.id,
        reply.id,
      ]);
      expect(pump.bound.get().activeResponse).toBeNull();
      expect(pump.bound.get().status).toBe("streaming");
      expect(pump.bound.get().sendLatchedAt).toBe(latchedAt);

      releasePost();
      await drainAsync();
      await pump.stop();
    },
  );

  /** Settle a missed turn end with history down, then hold the owed retry's item read. */
  async function holdOwedRetry(id: string) {
    let itemsDown: () => boolean | Promise<boolean> = () => true;
    const settled = await settleMissedEndWhileItemsDown(id, () => itemsDown());
    let releaseItems!: (down: boolean) => void;
    const itemsHeld = new Promise<boolean>((resolve) => {
      releaseItems = resolve;
    });
    itemsDown = () => itemsHeld;
    await advanceUntilRetryStarts(settled.pump, settled.newestSink);
    const setItemsDown = (down: boolean) => {
      itemsDown = () => down;
    };
    return { ...settled, releaseItems, setItemsDown };
  }

  it("keeps a send that starts while a missed reply's backfill retry is in flight", async () => {
    const id = "conv_retry_fresh_turn";
    const { pump, reply, newestSink, releaseItems } = await holdOwedRetry(id);

    void useChatStore.getState().send("now update the changelog", "agent_xyz");
    await drainAsync();
    newestSink().push(sse("session.status", { conversation_id: id, status: "running" }));
    await drainAsync();
    releaseItems(false);
    await drainAsync();

    expect(pump.bound.get().blocks.map((b) => b.ctx.itemId)).toEqual([pump.before.id, reply.id]);
    expect(pump.bound.get().status).toBe("streaming");
    expect(pump.bound.get().sessionStatus).toBe("running");

    await pump.stop();
  });

  it.each([
    ["success when an older retry fails after it", false],
    ["failure owed when an older retry succeeds after it", true],
  ])("keeps a reconnect backfill's %s", async (_outcome, reconnectFails) => {
    const id = `conv_retry_outrun_${reconnectFails ? "by_failure" : "by_success"}`;
    const { pump, reply, newestSink, releaseItems, setItemsDown } = await holdOwedRetry(id);
    const renderedIds = () => pump.bound.get().blocks.map((b) => b.ctx.itemId);
    const recovered = [pump.before.id, reply.id];

    setItemsDown(reconnectFails);
    newestSink().error();
    await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS);
    await drainAsync();
    expect(pump.sinks).toHaveLength(3);
    expect(renderedIds()).toEqual(reconnectFails ? [pump.before.id] : recovered);
    setItemsDown(false);
    releaseItems(!reconnectFails);
    await drainAsync();
    expect(renderedIds()).toEqual(recovered);

    // Only the newer reconnect's failure leaves history owed to the next status check.
    const fetchesBeforeCheck = pump.itemFetches();
    await advanceWithHeartbeats(newestSink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.itemFetches() > fetchesBeforeCheck).toBe(reconnectFails);
    const fetchesAfterCheck = pump.itemFetches();
    await advanceWithHeartbeats(newestSink, 2 * ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.itemFetches()).toBe(fetchesAfterCheck);
    expect(renderedIds()).toEqual(recovered);

    await pump.stop();
  });

  /**
   * Pump a conversation whose "Compacting…" spinner is owned by `owner`, and
   * whose status snapshot is `snapshot` (the idle seed when omitted).
   */
  async function startSpinnerSnapshotPump(
    id: string,
    owner: string,
    state: Partial<ConversationState>,
    snapshot?: Record<string, unknown>,
  ) {
    seedSession(id, []);
    const sinks: StreamSink[] = [];
    let snapshotFetches = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === `/v1/sessions/${id}/stream`) {
        const sink = pushableStream();
        sinks.push(sink);
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url.startsWith(`/v1/sessions/${id}?`) && (init?.method ?? "GET") === "GET") {
        snapshotFetches += 1;
        if (snapshot) return mockResponse(snapshot);
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest(id, {
      abortController: controller,
      ...state,
      blocks: [
        {
          type: "compaction_loading",
          ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: owner, itemId: null },
        },
      ],
    });
    const loop = startStreamPump(id, controller, bound.set, bound.get);
    await drainAsync();
    return {
      get sink() {
        return sinks.at(-1)!;
      },
      streamOpens: () => sinks.length,
      bound,
      snapshotFetches: () => snapshotFetches,
      spinnerIds: () =>
        bound
          .get()
          .blocks.filter((b) => b.type === "compaction_loading")
          .map((b) => b.ctx.responseId),
      stop: async () => {
        controller.abort();
        await drainAsync(2);
        await loop;
      },
    };
  }

  it("clears the open turn's compaction spinner when a status snapshot settles the turn", async () => {
    const pump = await startSpinnerSnapshotPump("conv_spinner_gap", "resp_live", {
      sessionStatus: "running",
      status: "streaming",
      activeResponse: { responseId: "resp_live", state: "streaming", error: null },
    });

    // Heartbeats keep the stream open while both the compaction terminal
    // and the turn's idle edge are missing, so the stream recycles to backfill.
    await advanceWithHeartbeats(pump.sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.streamOpens()).toBe(2);
    expect(pump.bound.get().activeResponse?.state).toBe("completed");
    expect(pump.spinnerIds()).toEqual([]);

    await pump.stop();
  });

  it("keeps a spinner shown after a stopped turn when a status snapshot arrives", async () => {
    const pump = await startSpinnerSnapshotPump("conv_spinner_stopped", "resp_stopped", {
      sessionStatus: "idle",
      status: "idle",
      activeResponse: {
        responseId: "resp_stopped",
        state: "cancelled",
        error: null,
        completedAt: Date.now(),
      },
    });

    await advanceWithHeartbeats(pump.sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(pump.snapshotFetches()).toBeGreaterThan(0);
    expect(pump.spinnerIds()).toEqual(["resp_stopped"]);

    await pump.stop();
  });

  it("hands spinners to a running turn a status snapshot reveals", async () => {
    // The live `running` edge naming the new turn was missed; the snapshot
    // reopens it, and the turn's own terminal edge must then take the spinner.
    const pump = await startSpinnerSnapshotPump(
      "conv_spinner_reopen",
      "resp_prev",
      {
        sessionStatus: "idle",
        status: "idle",
        activeResponse: {
          responseId: "resp_prev",
          state: "completed",
          error: null,
          completedAt: Date.now(),
        },
      },
      {
        id: "conv_spinner_reopen",
        agent_id: "agent_xyz",
        status: "running",
        active_response_id: "resp_new",
        created_at: 0,
        items: [],
        labels: {},
      },
    );

    await advanceWithHeartbeats(pump.sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();
    expect(pump.bound.get().activeResponse?.responseId).toBe("resp_new");
    expect(pump.spinnerIds()).toEqual(["resp_new"]);

    pump.sink.push(
      sse("session.status", {
        conversation_id: "conv_spinner_reopen",
        status: "idle",
        response_id: "resp_new",
      }),
    );
    await drainAsync();
    expect(pump.spinnerIds()).toEqual([]);

    await pump.stop();
  });

  it("keeps a live status event that arrives during snapshot reconciliation", async () => {
    seedSession("conv_status_race", []);
    const sink = pushableStream();
    let resolveSnapshot: ((response: Response) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_status_race/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (url.startsWith("/v1/sessions/conv_status_race?") && (init?.method ?? "GET") === "GET") {
        return new Promise<Response>((resolve) => {
          resolveSnapshot = resolve;
        });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_status_race", {
      abortController: controller,
      sessionStatus: "idle",
    });
    const loop = startStreamPump("conv_status_race", controller, bound.set, bound.get);
    await drainAsync();

    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(resolveSnapshot).not.toBeNull();

    sink.push(
      sse("session.status", {
        conversation_id: "conv_status_race",
        status: "running",
        response_id: "resp_new",
      }),
    );
    await drainAsync();
    expect(bound.get().sessionStatus).toBe("running");

    resolveSnapshot!(
      mockResponse({
        id: "conv_status_race",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        items: [],
        labels: {},
      }),
    );
    await drainAsync();

    expect(bound.get().sessionStatus).toBe("running");
    expect(bound.get().activeResponse).toMatchObject({
      responseId: "resp_new",
      state: "streaming",
    });

    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("discards a stale snapshot after a same-value live status event", async () => {
    seedSession("conv_same_status_race", []);
    const sink = pushableStream();
    let resolveSnapshot: ((response: Response) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_same_status_race/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (
        url.startsWith("/v1/sessions/conv_same_status_race?") &&
        (init?.method ?? "GET") === "GET"
      ) {
        return new Promise<Response>((resolve) => {
          resolveSnapshot = resolve;
        });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_same_status_race", {
      abortController: controller,
      sessionStatus: "idle",
      status: "idle",
      activeResponse: null,
    });
    const loop = startStreamPump("conv_same_status_race", controller, bound.set, bound.get);
    await drainAsync();

    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(resolveSnapshot).not.toBeNull();

    // This live terminal edge is value-equal locally, but it proves that the
    // earlier running snapshot resolving below is stale.
    sink.push(
      sse("session.status", {
        conversation_id: "conv_same_status_race",
        status: "idle",
      }),
    );
    await drainAsync();
    expect(bound.get().sessionStatus).toBe("idle");

    resolveSnapshot!(
      mockResponse({
        id: "conv_same_status_race",
        agent_id: "agent_xyz",
        status: "running",
        active_response_id: "resp_stale",
        created_at: 0,
        items: [],
        labels: {},
      }),
    );
    await drainAsync();

    expect(bound.get().sessionStatus).toBe("idle");
    expect(bound.get().status).toBe("idle");
    expect(bound.get().activeResponse).toBeNull();

    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("does not join an older shared session query", async () => {
    seedSession("conv_independent_snapshot", []);
    let resolveSharedQuery: ((value: unknown) => void) | null = null;
    const sharedQuery = client.fetchQuery<unknown>({
      queryKey: ["session", "conv_independent_snapshot"],
      queryFn: () =>
        new Promise<unknown>((resolve) => {
          resolveSharedQuery = resolve;
        }),
    });
    await drainAsync();

    const sink = pushableStream();
    let snapshotFetches = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_independent_snapshot/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (
        url.startsWith("/v1/sessions/conv_independent_snapshot?") &&
        (init?.method ?? "GET") === "GET"
      ) {
        snapshotFetches += 1;
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_independent_snapshot", {
      abortController: controller,
      sessionStatus: "running",
    });
    const loop = startStreamPump("conv_independent_snapshot", controller, bound.set, bound.get);
    await drainAsync();

    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    await drainAsync();

    expect(snapshotFetches).toBe(1);
    expect(bound.get().sessionStatus).toBe("idle");

    resolveSharedQuery!({ source: "older request" });
    await sharedQuery;
    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it("retries after a status snapshot request times out", async () => {
    seedSession("conv_status_timeout", []);
    const sink = pushableStream();
    let snapshotFetches = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_status_timeout/stream") {
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (
        url.startsWith("/v1/sessions/conv_status_timeout?") &&
        (init?.method ?? "GET") === "GET"
      ) {
        snapshotFetches += 1;
        if (snapshotFetches === 1) {
          return new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener(
              "abort",
              () => reject(new DOMException("aborted", "AbortError")),
              { once: true },
            );
          });
        }
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest("conv_status_timeout", {
      abortController: controller,
      sessionStatus: "running",
    });
    const loop = startStreamPump("conv_status_timeout", controller, bound.set, bound.get);
    await drainAsync();

    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(snapshotFetches).toBe(1);

    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_TIMEOUT_MS);
    await advanceWithHeartbeats(
      sink,
      ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS - ACTIVE_SESSION_STATUS_RECONCILE_TIMEOUT_MS,
    );
    await drainAsync();

    expect(snapshotFetches).toBe(2);
    expect(bound.get().sessionStatus).toBe("idle");

    controller.abort();
    await drainAsync(2);
    await loop;
  });

  it.each([
    ["no turn", null],
    [
      "a completed turn",
      { responseId: "resp_html_done", state: "completed" as const, error: null, completedAt: 1 },
    ],
  ])(
    "backs off on a login-page stream answer, then gives up with a notice after %s",
    async (_turn, activeResponse) => {
      seedSession("conv_html", []);
      let opens = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
          opens += 1;
          return loginPageResponse();
        }
        return defaultFetchHandler(input, init);
      });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: "conv_html",
        abortController: controller,
        activeResponse,
      });

      const loop = startStreamPump("conv_html", controller, setState, getState);
      await vi.advanceTimersByTimeAsync(100);
      // Rejected as a failed open → retried WITH backoff. Pumping the HTML
      // instead would read as a clean drop and reconnect with no delay.
      expect(opens).toBe(1);
      await vi.advanceTimersByTimeAsync(6_000);
      expect(opens).toBeGreaterThan(1);
      expect(opens).toBeLessThan(10);
      // A maintenance page during a restart answers the same way, so a short
      // run of them keeps retrying without a notice.
      await vi.advanceTimersByTimeAsync(24_000);
      expect(opens).toBeGreaterThan(3);
      expect(useChatStore.getState().blocks.filter((block) => block.type === "error")).toEqual([]);

      await vi.advanceTimersByTimeAsync(40_000);
      const opensAtGiveUp = opens;
      await vi.advanceTimersByTimeAsync(30_000);
      expect(opens).toBe(opensAtGiveUp);
      const state = useChatStore.getState();
      expect(state.status).toBe("idle");
      expect(state.activeResponse).toEqual(activeResponse);
      const errors = state.blocks.filter((block) => block.type === "error");
      expect(errors).toEqual([
        expect.objectContaining({
          code: "stream_unavailable",
          title: "The live connection to the assistant is unavailable",
        }),
      ]);
      controller.abort();
      await loop;
    },
  );

  it("restarts the login-page window after a successful stream open", async () => {
    seedSession("conv_html_reset", []);
    let answer: "login" | "open" = "login";
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        if (answer === "login") return loginPageResponse();
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_html_reset", abortController: controller });
    const errorBlocks = () => useChatStore.getState().blocks.filter((b) => b.type === "error");
    const streamOpens = () =>
      fetchMock.mock.calls.filter(([input]) => /\/stream$/.test(String(input))).length;

    const loop = startStreamPump("conv_html_reset", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(50_000);
    answer = "open";
    const opensBeforeOpen = streamOpens();
    await vi.advanceTimersByTimeAsync(6_000);
    expect(streamOpens()).toBeGreaterThan(opensBeforeOpen);

    answer = "login";
    sinks[0]?.close();
    await vi.advanceTimersByTimeAsync(50_000);
    expect(errorBlocks()).toEqual([]);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(errorBlocks()).toEqual([expect.objectContaining({ code: "stream_unavailable" })]);

    controller.abort();
    await loop;
  });

  // Only a successful open ends the window: a 503 or a failed connection between
  // login pages must not restart it, or a phone alternating with no network gives up never.
  it("keeps the login-page window across failed connections and 503s", async () => {
    seedSession("conv_html_mixed", []);
    const answers = ["login", "503", "network"] as const;
    let opens = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const answer = answers[opens % answers.length];
        opens += 1;
        if (answer === "login") return loginPageResponse();
        if (answer === "503") return mockResponse(null, { ok: false, status: 503 });
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_html_mixed", abortController: controller });
    const errorBlocks = () => useChatStore.getState().blocks.filter((b) => b.type === "error");

    const loop = startStreamPump("conv_html_mixed", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(50_000);
    expect(errorBlocks()).toEqual([]);
    await vi.advanceTimersByTimeAsync(100_000);
    expect(errorBlocks()).toEqual([expect.objectContaining({ code: "stream_unavailable" })]);

    controller.abort();
    await loop;
  });

  it.each([
    ["a login page", () => loginPageResponse()],
    ["a failed connection", () => Promise.reject(new TypeError("Failed to fetch"))],
  ])(
    "gives up with a sign-in notice once the probe reports the sign-in expired after %s",
    async (_answer, answerStream) => {
      seedSession("conv_expired_probe", []);
      let opens = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/v1/me")) return mockResponse({}, { ok: false, status: 401 });
        if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
          opens += 1;
          return answerStream();
        }
        return defaultFetchHandler(input, init);
      });
      const controller = new AbortController();
      useChatStore.setState({ conversationId: "conv_expired_probe", abortController: controller });

      const loop = startStreamPump("conv_expired_probe", controller, setState, getState);
      await vi.advanceTimersByTimeAsync(10_000);
      await loop;

      const state = useChatStore.getState();
      // Stopped on the probe's answer, well before the 60 s login-page window.
      expect(opens).toBeLessThan(5);
      expect(state.status).toBe("idle");
      expect(state.blocks.filter((block) => block.type === "error")).toEqual([
        expect.objectContaining({
          code: "sign_in_expired",
          title: "Your sign-in expired",
          message: "Reload the page to sign in again.",
        }),
      ]);
    },
  );

  it("keeps the reconnect loop going when the sign-in probe never answers", async () => {
    seedSession("conv_probe_hangs", []);
    let opens = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/v1/me")) {
        // Never answers, but rejects on abort like a real fetch.
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
        });
      }
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        opens += 1;
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_probe_hangs", abortController: controller });

    const loop = startStreamPump("conv_probe_hangs", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(60_000);

    // The probe is bounded by its read deadline, so the loop keeps opening streams.
    expect(opens).toBeGreaterThan(4);
    expect(useChatStore.getState().blocks.filter((block) => block.type === "error")).toEqual([]);
    controller.abort();
    await loop;
  });

  it("keeps retrying a failed connect while the sign-in probe cannot reach the server", async () => {
    seedSession("conv_probe_down", []);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/v1/me") || /\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_probe_down", abortController: controller });

    const loop = startStreamPump("conv_probe_down", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(70_000);

    // An unanswered probe is no evidence of an expired sign-in, so no notice appears.
    expect(useChatStore.getState().blocks.filter((block) => block.type === "error")).toEqual([]);
    controller.abort();
    await loop;
  });

  it("recycles a stale stream on tab-visible / network-online, but never a fresh one", async () => {
    seedSession("conv_wake", []);
    // Sinks that honor the fetch abort signal like the real fetch does:
    // aborting the attempt severs the in-flight body read.
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        init?.signal?.addEventListener("abort", () =>
          sink.error(new DOMException("aborted", "AbortError")),
        );
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_wake", abortController: controller });

    const loop = startStreamPump("conv_wake", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // Fresh bytes → a visibility return must NOT churn the connection.
    sinks[0]!.push(sse("session.heartbeat", {}));
    await drainAsync();
    document.dispatchEvent(new Event("visibilitychange"));
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // Silent past the stale window but before the stall guard's own
    // ceiling: the wake check must recycle NOW, not wait out the guard.
    await vi.advanceTimersByTimeAsync(SSE_STALE_RECYCLE_MS + 1_000);
    document.dispatchEvent(new Event("visibilitychange"));
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // Same staleness discovered via the browser regaining network.
    await vi.advanceTimersByTimeAsync(SSE_STALE_RECYCLE_MS + 1_000);
    window.dispatchEvent(new Event("online"));
    await drainAsync();
    expect(sinks).toHaveLength(3);

    const last = sinks[2]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  /** Drain reconcile's sequential await chain under fake timers. */
  async function drainAsync(turns = 25): Promise<void> {
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < turns; i += 1) {
      await vi.advanceTimersByTimeAsync(1);
    }
    /* oxlint-enable no-await-in-loop */
  }

  function gapUser(prefix: string, idx: number): ConversationItem {
    return userMessage(`${prefix}_${idx.toString().padStart(4, "0")}`, `${prefix} ${idx}`);
  }

  it.each([
    { fetched: "with a visible anchor", fetchedCount: 2 },
    { fetched: "hidden only", fetchedCount: 1 },
  ])(
    "keeps fetched history before a reconnect page that overlaps only live items ($fetched)",
    async ({ fetchedCount }) => {
      const [hidden, anchor] = [{ ...gapUser("hidden", 0), is_meta: true }, gapUser("anchor", 0)];
      // More than a page arrived over the live stream: rendered, but never fetched.
      const live = Array.from({ length: SESSION_HISTORY_PAGE_SIZE + 5 }, (_, i) =>
        gapUser("live", i),
      );
      const gap = gapUser("gap", 0);
      // Streamed after the reconnect page was read, so the page doesn't have it.
      const late = gapUser("late", 0);
      seedSession("conv_live_gap", [hidden, anchor, ...live]);
      const sinks = routeStreamOpens();
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: "conv_live_gap",
        abortController: controller,
        blocks: itemsToBlocks([hidden, anchor, ...live, late]),
        loadedItemIds: [hidden.id, anchor.id].slice(0, fetchedCount),
        hasMoreHistory: false,
        oldestItemId: hidden.id,
      });
      const loop = startStreamPump("conv_live_gap", controller, setState, getState);
      await drainAsync();
      seedSessionItems("conv_live_gap", [hidden, anchor, ...live, gap]);
      sinks[0]!.error();
      await drainAsync();
      expect(sinks).toHaveLength(2);

      const state = useChatStore.getState();
      expect(state.loadedItemIds).toEqual([hidden, anchor, ...live, gap].map((item) => item.id));
      const placed = withUncommittedUserBubbles(
        buildBubbles(state.blocks, state.activeResponse),
        [],
        [
          {
            pendingId: "pending_first",
            content: [],
            precedingItemIds: [hidden.id],
            followingItemIds: [anchor.id],
          },
        ],
        null,
        [],
        orderedTranscriptItemIds(state.loadedItemIds, state.blocks),
      );
      expect(
        placed.slice(0, 2).map((bubble) => (bubble.kind === "user" ? bubble.itemId : null)),
      ).toEqual(["pending_first", anchor.id]);

      const last = sinks[1]!;
      last.push("data: [DONE]\n\n");
      last.close();
      await drainAsync(2);
      await loop;
    },
  );

  it("keeps a streamed thought exactly once when its answer is still streaming across a reconnect", async () => {
    const question = gapUser("question", 0);
    const thought = {
      id: "rs_gap",
      type: "reasoning",
      status: "completed",
      response_id: "resp_gap",
      content: [{ type: "reasoning_text", text: "plan the answer\n" }],
      summary: [],
    } as ConversationItem;
    seedSession("conv_thought_gap", [question]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_thought_gap",
      abortController: controller,
      blocks: itemsToBlocks([question]),
    });
    const loop = startStreamPump("conv_thought_gap", controller, setState, getState);
    await drainAsync();
    const first = sinks[0]!;
    first.push(sse("response.created", { id: "resp_gap", status: "in_progress", output: [] }));
    first.push(sse("response.reasoning.started", {}));
    first.push(sse("response.reasoning_text.delta", { delta: "plan the answer\n" }));
    first.push(sse("response.output_item.done", { item: thought }));
    first.push(sse("response.output_text.delta", { delta: "Answer so far" }));
    await drainAsync();
    expect(useChatStore.getState().activeResponse?.state).toBe("streaming");

    // The answer is still streaming when the connection drops; history now holds the thought.
    seedSessionItems("conv_thought_gap", [question, thought]);
    first.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);
    const thoughts = useChatStore
      .getState()
      .blocks.filter(
        (block) =>
          (block.type === "reasoning_chunk" && block.text.includes("plan the answer")) ||
          (block.type === "reasoning_block" && block.reasoningText.includes("plan the answer")),
      );
    expect(thoughts).toHaveLength(1);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it.each([5, 100])(
    "retains hidden item ids after a reconnect gap of %i items",
    async (gapLength) => {
      const preGap = Array.from({ length: 30 }, (_, index) => gapUser("pre_hidden", index));
      const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
      seedSession("conv_hidden_gap", preGap);
      const sinks = routeStreamOpens();
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: "conv_hidden_gap",
        abortController: controller,
        blocks: itemsToBlocks(windowItems),
        loadedItemIds: windowItems.map((item) => item.id),
        hasMoreHistory: true,
        oldestItemId: windowItems[0]!.id,
      });
      const loop = startStreamPump("conv_hidden_gap", controller, setState, getState);
      await drainAsync();
      const gap = Array.from({ length: gapLength }, (_, index) => ({
        ...gapUser("gap_hidden", index),
        ...(index === gapLength - 2 ? { is_meta: true } : {}),
      }));
      seedSessionItems("conv_hidden_gap", [...preGap, ...gap]);
      sinks[0]!.error();
      await drainAsync();
      const expected = gapLength > 80 ? gap.slice(-INITIAL_WINDOW_ITEMS) : [...windowItems, ...gap];
      expect(useChatStore.getState().loadedItemIds).toEqual(expected.map((item) => item.id));
      expect(
        useChatStore.getState().blocks.some((block) => block.ctx.itemId === gap.at(-2)!.id),
      ).toBe(false);
      sinks[1]!.push("data: [DONE]\n\n");
      sinks[1]!.close();
      await drainAsync(2);
      await loop;
    },
  );

  it("backfills a multi-page disconnect gap until it reaches the rendered transcript", async () => {
    // 30 committed items; the rendered window is the newest 20.
    const preGap = Array.from({ length: 30 }, (_, i) => gapUser("pre", i));
    const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
    seedSession("conv_gap", preGap);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_gap",
      abortController: controller,
      blocks: itemsToBlocks(windowItems),
      hasMoreHistory: true,
      oldestItemId: windowItems[0]!.id,
    });

    const loop = startStreamPump("conv_gap", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // 45 items (> 2 pages) commit while the stream is down.
    const gap = Array.from({ length: 45 }, (_, i) => gapUser("gap", i));
    seedSessionItems("conv_gap", [...preGap, ...gap]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const state = useChatStore.getState();
    // Every gap item is present, in order, after the window — the single
    // newest page covers only the last 20, so pre-fix the 25 oldest gap
    // items would sit in a hole no code path could ever fetch.
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([
      ...windowItems.map((item) => item.id),
      ...gap.map((item) => item.id),
    ]);
    // Backfill is not a re-hydrate: the scroll-up cursor is untouched.
    expect(state.oldestItemId).toBe(windowItems[0]!.id);
    expect(state.hasMoreHistory).toBe(true);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps one row per tool call when a backfill re-reads calls the stream showed", async () => {
    // The stream names tool items by provisional ids; the saved items carry their own.
    const before = userMessage("resp_tool_gap_pre", "brief the worker");
    seedSession("conv_tool_gap", [before]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_tool_gap",
      abortController: controller,
      blocks: itemsToBlocks([before]),
    });

    const loop = startStreamPump("conv_tool_gap", controller, setState, getState);
    await drainAsync();
    const name = "sys_session_message";
    const args = '{"session_id":"s_worker","message":"Reproduce the bug."}';
    const live = sinks[0]!;
    live.push(sse("response.created", { id: "resp_tool_gap", status: "in_progress", output: [] }));
    live.push(
      sse("response.output_item.done", {
        item: { id: "fc_live", type: "function_call", call_id: "call_send", name, arguments: args },
      }),
    );
    live.push(
      sse("response.output_item.done", {
        item: {
          id: "fco_live",
          type: "function_call_output",
          response_id: "resp_tool_gap",
          call_id: "call_send",
          output: '{"queued": true}',
        },
      }),
    );
    live.push(sse("response.completed", { id: "resp_tool_gap", status: "completed", output: [] }));
    await drainAsync();

    const savedCall: ConversationItem = {
      id: "item_call",
      response_id: "resp_tool_gap",
      type: "function_call",
      status: "completed",
      name,
      arguments: args,
      call_id: "call_send",
    };
    const savedOutput: ConversationItem = {
      id: "item_output",
      response_id: "resp_tool_gap",
      type: "function_call_output",
      status: "completed",
      call_id: "call_send",
      output: '{"queued": true}',
    };
    seedSessionItems("conv_tool_gap", [before, savedCall, savedOutput]);
    live.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const blocks = useChatStore.getState().blocks;
    expect(blocks.filter((b) => b.type === "tool_group")).toHaveLength(1);
    expect(blocks.filter((b) => b.type === "tool_result")).toHaveLength(1);

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("re-hydrates the window when the gap outruns the backfill page cap", async () => {
    const preGap = Array.from({ length: 30 }, (_, i) => gapUser("pre", i));
    const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
    seedSession("conv_bigap", preGap);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_bigap",
      abortController: controller,
      blocks: itemsToBlocks(windowItems),
      hasMoreHistory: true,
      oldestItemId: windowItems[0]!.id,
    });

    const loop = startStreamPump("conv_bigap", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // 100 gap items: 4 backfill pages (80) can't reach the rendered
    // transcript, so reconcile must fall back to a fresh window.
    const gap = Array.from({ length: 100 }, (_, i) => gapUser("gap", i));
    seedSessionItems("conv_bigap", [...preGap, ...gap]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const state = useChatStore.getState();
    // The window was replaced wholesale with one fresh window fetch, exactly
    // as a cold bind loads it — not left with a mid-transcript hole, and not
    // paged in over several requests (which would shift the transcript under
    // a reader who never asked for this).
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual(
      gap.slice(-INITIAL_WINDOW_ITEMS).map((item) => item.id),
    );
    // The cursor was rewound to the fresh window's top, so everything older
    // (the pre-gap transcript included) is reachable again by paging up.
    expect(state.oldestItemId).toBe(gap.at(-INITIAL_WINDOW_ITEMS)!.id);
    expect(state.hasMoreHistory).toBe(true);

    // Scroll-up still pages from the window's top, one page at a time.
    await useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(
      [...preGap.slice(-OLDER_HISTORY_PAGE_ITEMS), ...gap].map((item) => item.id),
    );

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it.each([
    {
      path: "ordinary backfill",
      gapLength: 5,
      submission: { pending_id: "pending_shell", stable_id: "a".repeat(32) },
      clears: true,
    },
    {
      path: "the fresh-window fallback",
      gapLength: 100,
      submission: { pending_id: "pending_shell" },
      clears: true,
    },
    { path: "legacy history", gapLength: 5, submission: undefined, clears: false },
    { path: "direct terminal history", gapLength: 100, submission: {}, clears: false },
    {
      path: "an input before the fresh history window",
      gapLength: 101,
      submission: { pending_id: "pending_shell" },
      clears: false,
      shellFirst: true,
    },
  ])(
    "recovers a shell submission by identity through $path",
    async ({ gapLength, submission, clears, ...placement }) => {
      const id = `conv_shell_identity_${gapLength}`;
      const preGap = Array.from({ length: 30 }, (_, i) => gapUser("pre", i));
      const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
      seedSession(id, preGap);
      const sinks = routeStreamOpens();
      const controller = new AbortController();
      const queued = (tempId: string) => ({
        tempId,
        content: [{ type: "input_text" as const, text: "!ls" }],
      });
      const later = queued("pending_later");
      const pending = [queued("pending_shell"), later];
      useChatStore.setState({
        conversationId: id,
        abortController: controller,
        isNativeTerminalSession: true,
        blocks: itemsToBlocks(windowItems),
        pendingUserMessages: pending,
        hasMoreHistory: true,
        oldestItemId: windowItems[0]!.id,
      });
      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      const shell: ConversationItem = {
        id: "shell_gap",
        response_id: "resp_shell",
        status: "completed",
        type: "terminal_command",
        kind: "input",
        input: "ls",
        submission,
      };
      const gap = Array.from({ length: gapLength - 1 }, (_, i) => ({
        ...gapUser("gap", i),
        role: "assistant" as const,
      }));
      const shellFirst = "shellFirst" in placement && placement.shellFirst;
      seedSessionItems(id, [...preGap, ...(shellFirst ? [shell, ...gap] : [...gap, shell])]);
      sinks[0]!.error();
      await drainAsync();
      const expected = clears ? [later] : pending;
      expect(useChatStore.getState().pendingUserMessages).toEqual(expected);
      expect(useChatStore.getState().blocks.filter((b) => b.ctx.itemId === shell.id)).toHaveLength(
        shellFirst ? 0 : 1,
      );
      if (shellFirst) {
        await useChatStore.getState().loadMoreHistory();
        expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === shell.id)).toBe(true);
        expect(useChatStore.getState().pendingUserMessages).toEqual(pending);
      }
      if (clears)
        handleSessionEvent({
          type: "session_input_consumed",
          itemId: "legacy_shell",
          itemType: "message",
          clearedPendingId: "pending_shell",
          data: { role: "user", content: [{ type: "input_text", text: "!ls" }] },
        });
      expect(useChatStore.getState().pendingUserMessages).toEqual(expected);
      sinks[1]!.push("data: [DONE]\n\n");
      sinks[1]!.close();
      await drainAsync(2);
      await loop;
    },
  );

  it.each([
    { path: "ordinary backfill", gapLength: 5 },
    { path: "the fresh-window fallback", gapLength: 100 },
  ])(
    "retracts a native send's failure card when reconnect recovers its mirror through $path",
    async ({ gapLength }) => {
      const id = `conv_native_card_${gapLength}`;
      const preGap = Array.from({ length: 30 }, (_, i) => gapUser("pre", i));
      const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
      seedSession(id, preGap);
      const sinks = routeStreamOpens();
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: id,
        abortController: controller,
        isNativeTerminalSession: true,
        blocks: [
          ...itemsToBlocks(windowItems),
          unansweredSendCard({ stableId: "a".repeat(32), text: "ship it" }),
          // Its text matches only a pre-gap message, so this card stays.
          unansweredSendCard({ stableId: "b".repeat(32), text: "pre 25" }),
        ],
        hasMoreHistory: true,
        oldestItemId: windowItems[0]!.id,
      });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(sinks).toHaveLength(1);

      // The first send's mirror commits during the gap, under its own id.
      const gap = Array.from({ length: gapLength - 1 }, (_, i) => gapUser("gap", i));
      const mirror = {
        ...userMessage("mirror", "[Attached: /tmp/notes.md]\n\nship it"),
        id: "f".repeat(32),
      };
      seedSessionItems(id, [...preGap, ...gap, mirror]);
      sinks[0]!.error();
      await drainAsync();
      expect(sinks).toHaveLength(2);

      const cards = useChatStore
        .getState()
        .blocks.filter((block): block is ErrorBlock => block.type === "error");
      expect(cards.map((card) => card.unansweredSend?.text)).toEqual(["pre 25"]);

      const last = sinks[1]!;
      last.push("data: [DONE]\n\n");
      last.close();
      await drainAsync(2);
      await loop;
    },
  );

  it.each([
    { path: "ordinary backfill", gapLength: 5, refreshesWindow: false },
    { path: "the fresh-window fallback", gapLength: 100, refreshesWindow: true },
  ])(
    "clears the open turn's compaction spinner when reconnect recovers through $path",
    async ({ gapLength, refreshesWindow }) => {
      const id = `conv_spinner_gap_${gapLength}`;
      const preGap = Array.from({ length: 30 }, (_, i) => gapUser("pre", i));
      const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
      seedSession(id, preGap);
      const sinks: StreamSink[] = [];
      const heldItems: (() => void)[] = [];
      let holdItems = false;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === `/v1/sessions/${id}/stream`) {
          const sink = pushableStream();
          sinks.push(sink);
          return mockResponse(null, { bodyStream: sink.stream });
        }
        if (holdItems && url.startsWith(`/v1/sessions/${id}/items`)) {
          return new Promise<Response>((resolve) => {
            heldItems.push(() => resolve(defaultFetchHandler(input, init)));
          });
        }
        return defaultFetchHandler(input, init);
      });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: id,
        abortController: controller,
        blocks: itemsToBlocks(windowItems),
        hasMoreHistory: true,
        oldestItemId: windowItems[0]!.id,
        sessionStatus: "running",
        status: "streaming",
        activeResponse: { responseId: "resp_live", state: "streaming", error: null },
      });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();

      // The turn ends during the gap. Before reconcile's fetches land, the new
      // stream replays the turn header and the compaction progress it announced.
      const gap = Array.from({ length: gapLength }, (_, i) => gapUser("gap", i));
      seedSessionItems(id, [...preGap, ...gap]);
      holdItems = true;
      sinks[0]!.error();
      await drainAsync();
      expect(sinks).toHaveLength(2);
      sinks[1]!.push(
        sse("response.created", { id: "resp_live", status: "in_progress", output: [] }),
      );
      sinks[1]!.push(sse("response.compaction.in_progress", {}));
      await drainAsync();
      expect(useChatStore.getState().blocks.some((b) => b.type === "compaction_loading")).toBe(
        true,
      );

      holdItems = false;
      /* oxlint-disable no-await-in-loop */
      while (heldItems.length > 0) {
        heldItems.shift()!();
        await drainAsync();
      }
      /* oxlint-enable no-await-in-loop */

      const state = useChatStore.getState();
      // The intended recovery path ran: only the fallback replaces the window.
      expect(state.oldestItemId).toBe(
        refreshesWindow ? gap.at(-INITIAL_WINDOW_ITEMS)!.id : windowItems[0]!.id,
      );
      expect(state.activeResponse?.state).toBe("completed");
      expect(state.blocks.some((b) => b.type === "compaction_loading")).toBe(false);

      sinks[1]!.push("data: [DONE]\n\n");
      sinks[1]!.close();
      await drainAsync(2);
      await loop;
    },
  );

  it("tombstones native previews found only by capped re-hydration", async () => {
    const preGap = Array.from({ length: 30 }, (_, i) => gapUser("npre", i));
    const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
    const gap = Array.from({ length: 100 }, (_, i) => gapUser("ngap", i));
    const completed = assistantMessage("resp_cap", "authoritative", "message_cap");
    seedSession("conv_native_cap", preGap);

    const sinks: StreamSink[] = [];
    let injectedFreshCompletion = false;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (
        url.includes("/v1/sessions/conv_native_cap/items") &&
        new URL(url, "http://test.local").searchParams.get("limit") ===
          String(INITIAL_WINDOW_ITEMS) &&
        !injectedFreshCompletion
      ) {
        injectedFreshCompletion = true;
        seedSessionItems("conv_native_cap", [...preGap, ...gap, completed]);
      }
      return defaultFetchHandler(input, init);
    });

    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_native_cap",
      abortController: controller,
      blocks: itemsToBlocks(windowItems),
      hasMoreHistory: true,
      oldestItemId: windowItems[0]!.id,
    });
    const loop = startStreamPump("conv_native_cap", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    sinks[0]!.push(nativeDeltaFrame("message_cap", 0, "stale preview"));
    await drainAsync();
    expect(livePreviews().map((block) => block.ctx.itemId)).toEqual(["live:message_cap"]);

    seedSessionItems("conv_native_cap", [...preGap, ...gap]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);
    expect(injectedFreshCompletion).toBe(true);
    expect(livePreviews()).toEqual([]);
    expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toContain(completed.id);

    sinks[1]!.push(nativeDeltaFrame("message_cap", 1, "late preview"));
    await drainAsync();
    expect(livePreviews()).toEqual([]);

    sinks[1]!.push("data: [DONE]\n\n");
    sinks[1]!.close();
    await drainAsync(2);
    await loop;
  });

  it("splices the active turn's gap items after its already-rendered blocks", async () => {
    const toolItem = (id: string): ConversationItem => ({
      id,
      response_id: "resp_T",
      type: "mcp_call",
      status: "completed",
      name: "run_step",
      data: {},
    });
    const u1 = userMessage("resp_T", "kick off");
    const t1 = toolItem("tool_pre");
    const t2 = toolItem("tool_gap_1");
    const t3 = toolItem("tool_gap_2");
    // Server state: the streaming turn committed t2/t3 during the gap.
    seedSession("conv_turngap", [u1, t1, t2, t3]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_turngap",
      abortController: controller,
      // Pre-gap render: the turn's prompt + its first tool card.
      blocks: itemsToBlocks([u1, t1]),
      activeResponse: { responseId: "resp_T", state: "streaming", error: null },
      status: "streaming",
    });

    const loop = startStreamPump("conv_turngap", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const state = useChatStore.getState();
    // The gap items belong to the ACTIVE turn and are NEWER than its
    // already-rendered blocks, so they land after t1 — the pre-fix splice
    // put them before the turn's first block, i.e. above u1/t1.
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([u1.id, t1.id, t2.id, t3.id]);
    // The turn ended during the gap (snapshot status "idle"): the spinner
    // recovery still applies on this path.
    expect(state.activeResponse?.state).toBe("completed");
    expect(state.status).toBe("idle");

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("keeps reconciling a conversation the user navigated away from", async () => {
    // This used to assert the opposite: switch-away destroyed the window, so a
    // reconcile still in flight was stale and had to be discarded. A background
    // conversation now keeps its window AND must keep reconciling — the ingress
    // recycles every stream ~every 5 minutes, and the server keeps no replay
    // buffer, so skipping the repair would leave it silently missing events.
    const preGap = Array.from({ length: 30 }, (_, i) => gapUser("spre", i));
    const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
    seedSession("conv_stale", preGap);
    seedSession("conv_other", []);
    const sinks: StreamSink[] = [];
    let releaseBackfill: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (/\/v1\/sessions\/conv_stale\/items\?.*after=/.test(url) && releaseBackfill === null) {
        return new Promise<Response>((resolve) => {
          releaseBackfill = () => resolve(defaultFetchHandler(input, init));
        });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const { set: setStale, get: getStale } = bindConversationForTest("conv_stale", {
      abortController: controller,
      blocks: itemsToBlocks(windowItems),
      hasMoreHistory: true,
      oldestItemId: windowItems[0]!.id,
    });

    const loop = startStreamPump("conv_stale", controller, setStale, getStale);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // A drop mid-turn: the reconnect reconciles, and parks on its first
    // deferred backfill page.
    const gap = Array.from({ length: 100 }, (_, i) => gapUser("sgap", i));
    seedSessionItems("conv_stale", [...preGap, ...gap]);
    sinks[0]!.error();
    await drainAsync();
    expect(releaseBackfill).not.toBeNull();

    // The user leaves while that reconcile is still in flight.
    await useChatStore.getState().switchTo("conv_other");
    await drainAsync(5);

    // It resolves against the backgrounded conversation, which is still live.
    releaseBackfill!();
    await drainAsync();

    // The visible conversation is untouched...
    expect(useChatStore.getState().conversationId).toBe("conv_other");
    expect(useChatStore.getState().blocks).toEqual([]);
    // ...and conv_stale picked up the items it missed during the gap, so
    // returning to it shows a current transcript rather than one frozen at the
    // moment the stream dropped. The 100-item gap exceeds the backfill cap, so
    // the window is replaced wholesale rather than extended — what matters is
    // that it now ends at the newest item, not at the pre-gap tail.
    const staleIds = getStale().blocks.map((b) => b.ctx.itemId);
    expect(staleIds.at(-1)).toBe(gap.at(-1)!.id);
    expect(staleIds).not.toContain(windowItems.at(-1)!.id);

    // Release the conversation so the reconnect loop stops: a live entry keeps
    // reconnecting by design, which is exactly what this test asserts.
    releaseConversation("conv_stale");
    sinks[1]!.error();
    await drainAsync(2);
    await loop;
  });

  it("re-hydrate restores itemless blocks at their transcript time", async () => {
    const preGap = Array.from({ length: 30 }, (_, i) => gapUser("kpre", i));
    const windowItems = preGap.slice(-SESSION_HISTORY_PAGE_SIZE);
    seedSession("conv_keep", preGap);
    // The prompt is still parked server-side, so the snapshot lists it —
    // a card absent from `pending_elicitations` would (correctly) be
    // flipped to "Resolved elsewhere" by the elicitation reconcile
    // instead of staying answerable.
    seedPendingElicitations("conv_keep", [
      {
        type: "response.elicitation_request",
        elicitation_id: "elic_keep",
        params: {
          mode: "form",
          message: "Allow the tool call?",
          requestedSchema: null,
          phase: "tool_call",
          policy_name: "ask",
          content_preview: "",
        },
      },
    ]);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    // A cold-load-replayed approval card and a bind-time synthetic error:
    // both itemId-less with responseId "" (no streaming rid owns them).
    const approvalCard: ElicitationBlock = {
      type: "elicitation",
      ctx: {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "",
        itemId: null,
        clientCreatedAtS: 9_260,
      },
      elicitationId: "elic_keep",
      message: "Allow the tool call?",
      phase: "tool_call",
      policyName: "ask",
      contentPreview: "",
      requestedSchema: {},
      url: null,
      status: "pending",
      response: null,
    };
    const syntheticError: ErrorBlock = {
      type: "error",
      ctx: {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "",
        itemId: null,
        clientCreatedAtS: 9_580,
      },
      message: "boom",
      source: "",
      code: "task_failed",
    };
    useChatStore.setState({
      conversationId: "conv_keep",
      abortController: controller,
      blocks: [...itemsToBlocks(windowItems), approvalCard, syntheticError],
      hasMoreHistory: true,
      oldestItemId: windowItems[0]!.id,
    });

    const loop = startStreamPump("conv_keep", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    // 100 gap items: the backfill cap is outrun, forcing the re-hydrate.
    const gap = Array.from({ length: 100 }, (_, i) => gapUser("kgap", i));
    gap.forEach((item, i) => {
      item.created_at = 9_000 + i * 10;
    });
    seedSessionItems("conv_keep", [...preGap, ...gap]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const state = useChatStore.getState();
    // The fresh fetch returns ITEMS only — dropping these blocks would lose
    // the pending ApprovalCard (and the failure reason) with no way back.
    // Appending them after the fresh window was the ordering bug: a 9:26 card
    // rendered below messages from 10+ minutes later after reconnect.
    const ordered = state.blocks.map((b) => b.ctx.itemId ?? b.type);
    expect(ordered.indexOf("elicitation")).toBeLessThan(ordered.indexOf("msg_kgap_0080_user"));
    expect(ordered.indexOf("error")).toBeLessThan(ordered.indexOf("msg_kgap_0080_user"));
    const card = state.blocks.find((b): b is ElicitationBlock => b.type === "elicitation");
    expect(card?.elicitationId).toBe("elic_keep");
    expect(card?.status).toBe("pending");
    const err = state.blocks.find((b): b is ErrorBlock => b.type === "error");
    expect(err?.message).toBe("boom");

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  /** A native message-scoped live delta frame (`message_id` + chunk index). */
  function nativeDeltaFrame(messageId: string, index: number, delta: string): string {
    return sse("response.output_text.delta", { delta, message_id: messageId, index });
  }

  /** The `live:<messageId>` provisional preview blocks currently rendered. */
  function livePreviews(): Extract<AnyBlock, { type: "text_done" }>[] {
    return useChatStore
      .getState()
      .blocks.filter(
        (b): b is Extract<AnyBlock, { type: "text_done" }> =>
          b.type === "text_done" && (b.ctx.itemId?.startsWith("live:") ?? false),
      );
  }

  it("rebuilds a native live preview from the cumulative replay instead of appending", async () => {
    seedSession("conv_native_replay", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_native_replay", abortController: controller });

    const loop = startStreamPump("conv_native_replay", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    sinks[0]!.push(nativeDeltaFrame("m1", 0, "Hello "));
    sinks[0]!.push(nativeDeltaFrame("m1", 1, "wor"));
    await drainAsync();
    expect(livePreviews().map((b) => b.fullText)).toEqual(["Hello wor"]);

    // Drop mid-message. On the next connection the server replays the
    // message as ONE cumulative delta — the joined text so far at its
    // highest index, including the "ld!" chunk that fired into the dead
    // socket (see inflight_text.snapshot_for).
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);
    sinks[1]!.push(nativeDeltaFrame("m1", 2, "Hello world!"));
    await drainAsync();

    const previews = livePreviews();
    // Exactly one preview holding exactly the replayed text.
    // "Hello worHello world!" = the pre-fix bug: the pre-drop preview
    // survived the reconnect and the fresh pump appended the cumulative
    // replay onto it.
    expect(previews.map((b) => b.fullText)).toEqual(["Hello world!"]);
    expect(previews[0]!.ctx.itemId).toBe("live:m1");

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("drops a native live preview whose message committed during the gap", async () => {
    seedSession("conv_native_commit", []);
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_native_commit", abortController: controller });

    const loop = startStreamPump("conv_native_commit", controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);

    sinks[0]!.push(nativeDeltaFrame("m2", 0, "Hello world!"));
    await drainAsync();
    expect(livePreviews().map((b) => b.fullText)).toEqual(["Hello world!"]);

    // The message commits while the socket is dead: the server removes
    // it from reconnect replay (no replay on the next connection) and
    // it lands in the items store instead.
    seedSessionItems("conv_native_commit", [assistantMessage("resp_n", "Hello world!")]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // The stale preview is gone — kept, it would double-render beside
    // the committed copy the reconnect backfill splices in.
    expect(livePreviews()).toEqual([]);
    const dones = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done");
    // Exactly one rendering of the text: the backfilled committed item.
    // 2 = the pre-fix duplicate (stale preview + committed item).
    expect(dones.map((b) => b.ctx.itemId)).toEqual(["msg_resp_n_asst"]);
    expect(dones[0]!.fullText).toBe("Hello world!");

    const last = sinks[1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  });

  it("staggers a background conversation's reconnect but never the visible one", async () => {
    // Every stream is recycled by the ingress at ~5 minutes, so streams opened
    // together drop together. Without a stagger, a tab holding N conversations
    // fires N reconnects — each with a snapshot + items fetch — in one burst.
    // Mid-range jitter: a random draw under 1 ms would land inside the first tick.
    const random = vi.spyOn(Math, "random").mockReturnValue(0.5);
    onTestFinished(() => random.mockRestore());
    seedSession("conv_fg", []);
    seedSession("conv_bg", []);
    const opens: string[] = [];
    const sinks = new Map<string, StreamSink[]>();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const match = /\/v1\/sessions\/([^/?]+)\/stream/.exec(url);
      if (match) {
        const id = match[1]!;
        opens.push(id);
        const sink = pushableStream();
        sinks.set(id, [...(sinks.get(id) ?? []), sink]);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });

    // conv_bg is bound first, then conv_fg becomes the visible one.
    const bg = bindConversationForTest("conv_bg");
    const bgController = new AbortController();
    const bgLoop = startStreamPump("conv_bg", bgController, bg.set, bg.get);
    await vi.advanceTimersByTimeAsync(1);
    const fg = bindConversationForTest("conv_fg");
    const fgController = new AbortController();
    const fgLoop = startStreamPump("conv_fg", fgController, fg.set, fg.get);
    await vi.advanceTimersByTimeAsync(1);
    expect(opens).toEqual(["conv_bg", "conv_fg"]);

    // Both drop at the same instant, as the ingress deadline would do.
    sinks.get("conv_bg")![0]!.error();
    sinks.get("conv_fg")![0]!.error();
    await vi.advanceTimersByTimeAsync(1);

    // The visible conversation reconnects immediately; the background one waits.
    expect(opens.slice(2)).toEqual(["conv_fg"]);

    // Past the jitter ceiling, the background conversation has reconnected too.
    await vi.advanceTimersByTimeAsync(4000);
    expect(opens.slice(2).sort()).toEqual(["conv_bg", "conv_fg"]);

    releaseConversation("conv_bg");
    releaseConversation("conv_fg");
    bgController.abort();
    fgController.abort();
    for (const list of sinks.values()) {
      for (const sink of list.slice(1)) sink.close();
    }
    await drainAsync(2);
    await Promise.all([bgLoop, fgLoop]);
  });

  it("recomputes the idle flag on every reconnect, so a backgrounded tab reports idle", async () => {
    // The `idle` query param on the stream GET is the whole presence uplink, so
    // the flag has to be recomputed at each (re)connect rather than reused from
    // the first open — that is what keeps presence eventually-correct even when
    // a background tab's debounce timer never fires.
    //
    // This covers the recompute, NOT the abort that triggers it: the mock body
    // stream has no signal wiring, so the drop is simulated explicitly below.
    // `presenceAttemptControllers` (one controller per live stream) is covered
    // directly in "presence idle tracker" instead.
    seedSession("conv_pflip", []);
    const opened: { id: string; idle: boolean }[] = [];
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const match = /\/v1\/sessions\/([^/?]+)\/stream(\?idle=true)?$/.exec(url);
      if (match) {
        opened.push({ id: match[1]!, idle: match[2] !== undefined });
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });

    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_pflip", abortController: controller });
    const loop = startStreamPump("conv_pflip", controller, setState, getState);
    await vi.advanceTimersByTimeAsync(1);
    expect(opened).toEqual([{ id: "conv_pflip", idle: false }]);

    // Tab goes hidden; past the debounce the tracker reports idle by aborting
    // the live attempt.
    Object.defineProperty(document, "hidden", { value: true, configurable: true });
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(PRESENCE_IDLE_AFTER_MS + 1000);

    // A real fetch errors the response body when its signal aborts; the mock
    // stream has no signal wiring, so surface that here. The pump reads the
    // failed read as a drop and reopens carrying the recomputed idle flag.
    sinks[0]!.error(Object.assign(new Error("aborted"), { name: "AbortError" }));
    await vi.advanceTimersByTimeAsync(6000);

    expect(opened.slice(1)).toEqual([{ id: "conv_pflip", idle: true }]);

    Object.defineProperty(document, "hidden", { value: false, configurable: true });
    controller.abort();
    // Only the reopened stream is still open — the first was errored above.
    sinks[sinks.length - 1]!.close();
    await drainAsync(2);
    await loop;
  });

  // A stream opened before its session's host was known sits on the wrong
  // replica; learning the routing host must re-key it and reconcile the gap.
  describe("routing-host rebind", () => {
    const SLICE_KEY = "X-Databricks-Omnigent-Slice-Key";

    interface StreamOpen {
      headers: Headers;
      aborted: boolean;
    }

    interface KeyedStreamRoute {
      sinks: StreamSink[];
      opens: StreamOpen[];
      /** Network order: `open:<key|none>`, `snapshot:<id>`, `items:<id>`. */
      log: string[];
    }

    // A real fetch's abort rejection. Plain Error: jsdom's DOMException is not
    // `instanceof Error` here, so the pump would misread it as a failed open.
    function abortError(): Error {
      return Object.assign(new Error("aborted"), { name: "AbortError" });
    }

    /**
     * `routeStreamOpens` plus per-open routing headers and abort wiring (a real
     * fetch fails on abort). `snapshotExtras` adds host/parent fields to a GET
     * snapshot; `pendingFirstOpenFor` parks that session's first open pre-headers,
     * and `failFirstOpenFor` answers it with a 503.
     */
    // A hostless open carries the client's own random key.
    const CLIENT_KEY_RE = /^[0-9a-f]{32}$/;
    function routeLabel(key: string | null): string {
      if (key === null) return "none";
      return CLIENT_KEY_RE.test(key) ? "client" : key;
    }

    function routeKeyedStreamOpens(
      opts: {
        snapshotExtras?: Map<string, Record<string, unknown>>;
        pendingFirstOpenFor?: string;
        failFirstOpenFor?: string;
      } = {},
    ): KeyedStreamRoute {
      const sinks: StreamSink[] = [];
      const opens: StreamOpen[] = [];
      const log: string[] = [];
      let firstOpenParked = false;
      let firstOpenFailed = false;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const path = url.split("?")[0]!;
        const streamMatch = /^\/v1\/sessions\/([^/]+)\/stream$/.exec(path);
        if (streamMatch) {
          const open: StreamOpen = { headers: new Headers(init?.headers), aborted: false };
          opens.push(open);
          log.push(`open:${routeLabel(open.headers.get(SLICE_KEY))}`);
          if (opts.failFirstOpenFor === streamMatch[1] && !firstOpenFailed) {
            firstOpenFailed = true;
            return mockResponse({}, { ok: false, status: 503 });
          }
          if (opts.pendingFirstOpenFor === streamMatch[1] && !firstOpenParked) {
            firstOpenParked = true;
            return new Promise<Response>((_resolve, reject) => {
              init?.signal?.addEventListener("abort", () => {
                open.aborted = true;
                reject(abortError());
              });
            });
          }
          const sink = pushableStream();
          sinks.push(sink);
          init?.signal?.addEventListener("abort", () => {
            open.aborted = true;
            sink.error(abortError());
          });
          return mockResponse(null, { bodyStream: sink.stream });
        }
        const itemsMatch = /^\/v1\/sessions\/([^/]+)\/items$/.exec(path);
        if (itemsMatch) log.push(`items:${itemsMatch[1]!}`);
        const snapshotMatch = /^\/v1\/sessions\/([^/]+)$/.exec(path);
        if (snapshotMatch && (init?.method ?? "GET") === "GET") {
          const sessionId = snapshotMatch[1]!;
          log.push(`snapshot:${sessionId}`);
          const extras = opts.snapshotExtras?.get(sessionId);
          if (extras !== undefined) {
            return mockResponse({
              id: sessionId,
              agent_id: "agent_xyz",
              status: "idle",
              created_at: 0,
              items: sessionSnapshots.get(sessionId) ?? [],
              labels: {},
              pending_elicitations: [],
              pending_inputs: [],
              ...extras,
            });
          }
        }
        return defaultFetchHandler(input, init);
      });
      return { sinks, opens, log };
    }

    /** Optimistic bubble for a message whose commit this stream never saw. */
    function postedBubble(tempId: string, text: string): PendingUserMessage {
      return { tempId, content: [{ type: "input_text", text }], posted: true };
    }

    /** Frame proving a stream is the one being pumped: flips sessionStatus. */
    function runningStatus(id: string): string {
      return sse("session.status", {
        conversation_id: id,
        status: "running",
        response_id: "resp_live",
      });
    }

    async function teardown(controller: AbortController, loop: Promise<void>): Promise<void> {
      controller.abort();
      await drainAsync(2);
      await loop;
    }

    // Keyed routing is only enabled in workspace mode. Elsewhere no request is
    // keyed, so the rebind has nothing to correct.
    function workspaceMode(): void {
      vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "true");
    }

    afterEach(() => {
      vi.unstubAllEnvs();
    });

    it("re-keys a healthy hostless stream once the session's routing host is learned", async () => {
      workspaceMode();
      const id = "conv_rekey_learned";
      seedSession(id, []);
      const extras = new Map<string, Record<string, unknown>>([[id, { host_id: null }]]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras });
      const controller = new AbortController();
      useChatStore.setState({ conversationId: id, abortController: controller });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);
      // Opened before the host was known: on the client key.
      expect(route.opens[0]!.headers.get(SLICE_KEY)).toMatch(CLIENT_KEY_RE);

      // Bytes are flowing, so no stale or stall path could explain a recycle.
      route.sinks[0]!.push(sse("session.heartbeat", {}));
      await drainAsync();
      expect(route.opens).toHaveLength(1);

      // The managed host is assigned: what the forced snapshot refresh after
      // wrong_replica, or the sidebar poll, records on the map.
      extras.set(id, { host_id: "host_b" });
      setSessionHost(id, "host_b");
      await drainAsync(50);

      expect(route.opens).toHaveLength(2);
      expect(route.opens[0]!.aborted).toBe(true);
      expect(route.opens[1]!.headers.get(SLICE_KEY)).toBe("host_b");
      expect(route.opens[1]!.aborted).toBe(false);
      // Only the attempt was recycled; the binding itself is intact.
      expect(controller.signal.aborted).toBe(false);
      expect(useChatStore.getState().abortController).toBe(controller);

      // The re-keyed stream is the one being pumped now.
      route.sinks[1]!.push(runningStatus(id));
      await drainAsync();
      expect(useChatStore.getState().sessionStatus).toBe("running");

      await teardown(controller, loop);
      setSessionHost(id, null);
    });

    it("reconciles the gap on a re-key: snapshot and items refetched, pending bubble acked", async () => {
      workspaceMode();
      const id = "conv_rekey_gap";
      const before = userMessage("rekey_pre", "before the gap");
      seedSession(id, [before]);
      const extras = new Map<string, Record<string, unknown>>([[id, { host_id: null }]]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: id,
        abortController: controller,
        blocks: itemsToBlocks([before]),
        pendingUserMessages: [postedBubble("pend_rekey", "only once")],
      });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(route.log).toEqual(["open:client"]);

      // The message was dispatched on the owning replica while this stream sat
      // on the wrong one: its commit and the reply never arrived here.
      const committed = userMessage("rekey_gap", "only once");
      const reply = assistantMessage("rekey_gap", "the reply");
      seedSessionItems(id, [before, committed, reply]);
      extras.set(id, { host_id: "host_b" });
      setSessionHost(id, "host_b");
      await drainAsync(50);

      expect(route.log.filter((entry) => entry.startsWith("open:"))).toEqual([
        "open:client",
        "open:host_b",
      ]);
      const reopenedAt = route.log.indexOf("open:host_b");
      expect(route.log.indexOf(`snapshot:${id}`)).toBeGreaterThan(reopenedAt);
      expect(route.log.indexOf(`items:${id}`)).toBeGreaterThan(reopenedAt);
      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, committed.id, reply.id]);

      await teardown(controller, loop);
      setSessionHost(id, null);
    });

    it.each([
      { replayedLoop: false, humanCommitted: false, replayedHuman: true },
      { replayedLoop: true, humanCommitted: false, replayedHuman: true },
      { replayedLoop: true, humanCommitted: true, replayedHuman: false },
      { replayedLoop: true, humanCommitted: true, replayedHuman: true },
    ])(
      "reconciles a /loop gap (replayed loop: $replayedLoop, human committed: $humanCommitted, replayed human: $replayedHuman)",
      async ({ replayedLoop, humanCommitted, replayedHuman }) => {
        workspaceMode();
        const id = "conv_rekey_loop";
        const before = userMessage("loop_pre", "before the gap");
        seedSession(id, [before]);
        const extras = new Map<string, Record<string, unknown>>([[id, { host_id: null }]]);
        routeKeyedStreamOpens({ snapshotExtras: extras });
        const controller = new AbortController();
        const queued = replayedLoop
          ? [
              {
                tempId: "pending_loop",
                replayed: true,
                origin: "loop",
                content: [{ type: "input_text" as const, text: "check\r\nCI" }],
              },
            ]
          : [];
        const waiting = replayedHuman
          ? {
              tempId: "pending_waiting",
              replayed: true,
              content: [{ type: "input_text" as const, text: "check\r\nCI" }],
            }
          : postedBubble("pending_waiting", "check\r\nCI");
        const mine = postedBubble("pend_mine", "still on its way");
        useChatStore.setState({
          conversationId: id,
          abortController: controller,
          blocks: itemsToBlocks([before]),
          pendingUserMessages: [...queued, waiting, mine],
        });

        const loop = startStreamPump(id, controller, setState, getState);
        await drainAsync();

        // The run was delivered while this stream sat on the wrong replica.
        const run = { ...userMessage("loop_gap", "[attachment]\ncheck\nCI"), origin: "loop" };
        const committed = humanCommitted
          ? [userMessage("human_gap", "[attachment]\ncheck\nCI")]
          : [];
        seedSessionItems(id, [before, run, ...committed]);
        extras.set(id, {
          host_id: "host_b",
          pending_inputs: humanCommitted
            ? []
            : [{ pending_id: "pending_waiting", content: waiting.content }],
        });
        setSessionHost(id, "host_b");
        await drainAsync(50);

        // Each delivered input settles once; a later local send stays pending.
        const state = useChatStore.getState();
        expect(state.pendingUserMessages).toEqual(humanCommitted ? [mine] : [waiting, mine]);
        expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([
          before.id,
          run.id,
          ...committed.map((item) => item.id),
        ]);

        await teardown(controller, loop);
        setSessionHost(id, null);
      },
    );

    it("forces gap reconciliation when the host is learned while the first open is still pending", async () => {
      workspaceMode();
      const id = "conv_rekey_pending_open";
      const before = userMessage("pend_pre", "before the gap");
      seedSession(id, [before]);
      const extras = new Map<string, Record<string, unknown>>([[id, { host_id: null }]]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras, pendingFirstOpenFor: id });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: id,
        abortController: controller,
        blocks: itemsToBlocks([before]),
        pendingUserMessages: [postedBubble("pend_open", "only once")],
      });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      // The keyless open's headers never arrive: nothing has connected yet.
      expect(route.log).toEqual(["open:client"]);
      expect(route.sinks).toHaveLength(0);

      const committed = userMessage("pend_gap", "only once");
      const reply = assistantMessage("pend_gap", "the reply");
      seedSessionItems(id, [before, committed, reply]);
      extras.set(id, { host_id: "host_b" });
      setSessionHost(id, "host_b");
      await drainAsync(50);

      expect(route.opens).toHaveLength(2);
      expect(route.opens[0]!.aborted).toBe(true);
      expect(route.opens[1]!.headers.get(SLICE_KEY)).toBe("host_b");
      // Never having connected is no reason to skip the gap: the snapshot that
      // hydrated `before` predates the keyed subscription, so anything committed
      // in between must be backfilled on this first keyed connection.
      const reopenedAt = route.log.indexOf("open:host_b");
      expect(route.log.indexOf(`snapshot:${id}`)).toBeGreaterThan(reopenedAt);
      expect(route.log.indexOf(`items:${id}`)).toBeGreaterThan(reopenedAt);
      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, committed.id, reply.id]);

      await teardown(controller, loop);
      setSessionHost(id, null);
    });

    it("forces gap reconciliation when the host is learned during a failed open's backoff", async () => {
      workspaceMode();
      const id = "conv_rekey_backoff";
      const before = userMessage("backoff_pre", "before the gap");
      seedSession(id, [before]);
      const extras = new Map<string, Record<string, unknown>>([[id, { host_id: null }]]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras, failFirstOpenFor: id });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: id,
        abortController: controller,
        blocks: itemsToBlocks([before]),
        pendingUserMessages: [postedBubble("pend_backoff", "only once")],
      });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      // The keyless open failed; the first backoff (125-250 ms) is pending.
      expect(route.log).toEqual(["open:client"]);

      const committed = userMessage("backoff_gap", "only once");
      const reply = assistantMessage("backoff_gap", "the reply");
      seedSessionItems(id, [before, committed, reply]);
      extras.set(id, { host_id: "host_b" });
      setSessionHost(id, "host_b");
      await vi.advanceTimersByTimeAsync(250);
      await drainAsync(50);

      expect(route.log.filter((entry) => entry.startsWith("open:"))).toEqual([
        "open:client",
        "open:host_b",
      ]);
      // No attempt was live to recycle, but the host still changed after the
      // bind snapshot, so the first keyed connection must backfill the gap.
      const reopenedAt = route.log.indexOf("open:host_b");
      expect(route.log.indexOf(`snapshot:${id}`)).toBeGreaterThan(reopenedAt);
      expect(route.log.indexOf(`items:${id}`)).toBeGreaterThan(reopenedAt);
      const state = useChatStore.getState();
      expect(state.pendingUserMessages).toEqual([]);
      expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([before.id, committed.id, reply.id]);

      await teardown(controller, loop);
      setSessionHost(id, null);
    });

    it("rebinds a hostless child's stream when its parent's host is learned", async () => {
      workspaceMode();
      const parent = "conv_rekey_parent";
      const child = "conv_rekey_child";
      seedSession(child, []);
      const extras = new Map<string, Record<string, unknown>>([
        [child, { host_id: null, parent_session_id: parent }],
      ]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras });
      setSessionParent(child, parent);
      const controller = new AbortController();
      useChatStore.setState({ conversationId: child, abortController: controller });

      const loop = startStreamPump(child, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);
      expect(route.opens[0]!.headers.get(SLICE_KEY)).toMatch(CLIENT_KEY_RE);

      // The child keys by its nearest host-bound ancestor.
      setSessionHost(parent, "host_p");
      expect(getSessionHost(child)).toBe("host_p");
      await drainAsync(50);

      expect(route.opens).toHaveLength(2);
      expect(route.opens[0]!.aborted).toBe(true);
      expect(route.opens[1]!.headers.get(SLICE_KEY)).toBe("host_p");

      await teardown(controller, loop);
      setSessionHost(parent, null);
      setSessionParent(child, null);
    });

    it("rebinds a child whose parent link is learned after the parent's host is known", async () => {
      workspaceMode();
      const parent = "conv_rekey_late_parent";
      const child = "conv_rekey_late_child";
      seedSession(child, []);
      const extras = new Map<string, Record<string, unknown>>([
        [child, { host_id: null, parent_session_id: null }],
      ]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras });
      setSessionHost(parent, "host_p");
      const controller = new AbortController();
      useChatStore.setState({ conversationId: child, abortController: controller });

      const loop = startStreamPump(child, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);
      // No parent link yet, so the child resolves no host of its own.
      expect(route.opens[0]!.headers.get(SLICE_KEY)).toMatch(CLIENT_KEY_RE);

      // A cold /c/<child> open learns the parent from the child's own snapshot
      // after the parent's host is already on the map.
      extras.set(child, { host_id: null, parent_session_id: parent });
      setSessionParent(child, parent);
      expect(getSessionHost(child)).toBe("host_p");
      await drainAsync(50);

      expect(route.opens).toHaveLength(2);
      expect(route.opens[0]!.aborted).toBe(true);
      expect(route.opens[1]!.headers.get(SLICE_KEY)).toBe("host_p");

      await teardown(controller, loop);
      setSessionParent(child, null);
      setSessionHost(parent, null);
    });

    it("ignores same-host, null, and unrelated-session notifications", async () => {
      workspaceMode();
      const id = "conv_rekey_steady";
      seedSession(id, []);
      const extras = new Map<string, Record<string, unknown>>([[id, { host_id: "host_b" }]]);
      const route = routeKeyedStreamOpens({ snapshotExtras: extras });
      setSessionHost(id, "host_b");
      const controller = new AbortController();
      useChatStore.setState({ conversationId: id, abortController: controller });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);
      expect(route.opens[0]!.headers.get(SLICE_KEY)).toBe("host_b");

      // Re-recording the same host, as every sidebar poll does.
      setSessionHost(id, "host_b");
      await drainAsync();
      // Another session's routing changes.
      setSessionHost("conv_rekey_other", "host_z");
      setSessionParent("conv_rekey_other_child", "conv_rekey_other");
      await drainAsync();
      // A row that momentarily omits the host must not churn the connection,
      // and re-recording the attempt's own host afterwards is not a change.
      setSessionHost(id, null);
      await drainAsync();
      setSessionHost(id, "host_b");
      await drainAsync(50);

      expect(route.opens).toHaveLength(1);
      expect(route.opens[0]!.aborted).toBe(false);
      expect(controller.signal.aborted).toBe(false);

      await teardown(controller, loop);
      setSessionHost(id, null);
      setSessionHost("conv_rekey_other", null);
      setSessionParent("conv_rekey_other_child", null);
    });

    it("does not reopen a released conversation's stream on a host change", async () => {
      workspaceMode();
      const id = "conv_rekey_released";
      seedSession(id, []);
      const route = routeKeyedStreamOpens();
      const controller = new AbortController();
      useChatStore.setState({ conversationId: id, abortController: controller });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);

      conversationRegistry.release(id);
      setSessionHost(id, "host_b");
      await drainAsync(50);
      expect(route.opens).toHaveLength(1);

      // Release may or may not have severed the attempt; tear down explicitly so
      // the parked read settles either way.
      await teardown(controller, loop);
      setSessionHost(id, null);
    });

    it("does not reopen after the binding itself was aborted", async () => {
      workspaceMode();
      const id = "conv_rekey_aborted";
      seedSession(id, []);
      const route = routeKeyedStreamOpens();
      const controller = new AbortController();
      useChatStore.setState({ conversationId: id, abortController: controller });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);

      await teardown(controller, loop);

      setSessionHost(id, "host_b");
      await drainAsync(50);
      expect(route.opens).toHaveLength(1);
      setSessionHost(id, null);
    });

    it("stays inert outside workspace mode", async () => {
      const id = "conv_rekey_standalone";
      seedSession(id, []);
      const route = routeKeyedStreamOpens();
      const controller = new AbortController();
      useChatStore.setState({ conversationId: id, abortController: controller });

      const loop = startStreamPump(id, controller, setState, getState);
      await drainAsync();
      expect(route.opens).toHaveLength(1);
      expect(route.opens[0]!.headers.has(SLICE_KEY)).toBe(false);

      // An unsharded server routes every request to its one replica: learning
      // a host changes nothing about where the stream should live.
      setSessionHost(id, "host_b");
      await drainAsync(50);
      expect(route.opens).toHaveLength(1);
      expect(route.opens[0]!.aborted).toBe(false);

      await teardown(controller, loop);
      setSessionHost(id, null);
    });

    it("opens a host-bound session on its host's replica, where its launch stage lives", async () => {
      workspaceMode();
      const id = "conv_open_on_host";
      seedSession(id, []);
      const route = routeKeyedStreamOpens({
        snapshotExtras: new Map([[id, { host_id: "host_b" }]]),
      });
      const routed = fetchMock.getMockImplementation()!;
      // Only the replica running the sandbox wake holds its stage.
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const path = (typeof input === "string" ? input : input.toString()).split("?")[0];
        const onHostReplica = new Headers(init?.headers).get(SLICE_KEY) === "host_b";
        if (path === `/v1/sessions/${id}` && onHostReplica && (init?.method ?? "GET") === "GET") {
          return Promise.resolve(
            mockResponse({
              id,
              agent_id: "agent_xyz",
              status: "idle",
              created_at: 0,
              items: [],
              labels: {},
              pending_elicitations: [],
              pending_inputs: [],
              host_id: "host_b",
              sandbox_status: { stage: "provisioning", error: null, provider: "arclet" },
            }),
          );
        }
        return routed(input, init);
      });

      await useChatStore.getState().switchTo(id);
      await drainAsync();

      expect(useChatStore.getState().sandboxStatus?.stage).toBe("provisioning");
      expect(route.opens.map((open) => open.headers.get(SLICE_KEY))).toEqual(["host_b"]);
      setSessionHost(id, null);
    });
  });
});

// The first-message handoff from the landing composer to ChatPage. The
// read-once delete is what replaces the old router-state clear: it must
// return the prompt exactly once so a refresh/back can't replay it.
describe("pending initial prompt transport", () => {
  it("returns the stashed prompt exactly once, then null", () => {
    setPendingInitialPrompt("conv_abc", { text: "read the README", skill: null });
    // First consume yields the stashed prompt verbatim.
    expect(consumePendingInitialPrompt("conv_abc")).toEqual({
      text: "read the README",
      skill: null,
    });
    // Second consume yields null — the delete prevents a replay.
    expect(consumePendingInitialPrompt("conv_abc")).toBeNull();
  });

  it("keeps stashed prompts in order, and a returned one goes back to the front", () => {
    setPendingInitialPrompt("conv_order", { text: "one", skill: null });
    setPendingInitialPrompt("conv_order", { text: "two", skill: null });
    const one = consumePendingInitialPrompt("conv_order");
    setPendingInitialPrompt("conv_order", { text: "three", skill: null });
    returnPendingInitialPrompt("conv_order", one!);
    expect(consumePendingInitialPrompt("conv_order")?.text).toBe("one");
    expect(consumePendingInitialPrompt("conv_order")?.text).toBe("two");
    expect(consumePendingInitialPrompt("conv_order")?.text).toBe("three");
    expect(consumePendingInitialPrompt("conv_order")).toBeNull();
  });

  it("returns null for a conversation with no pending prompt", () => {
    expect(consumePendingInitialPrompt("conv_never_set")).toBeNull();
  });

  it("tells a page's listener about prompts stashed for its conversation, until it unsubscribes", () => {
    const heard: string[] = [];
    const stop = onPendingInitialPrompt("conv_listened", () => heard.push("conv_listened"));
    setPendingInitialPrompt("conv_listened", { text: "first", skill: null });
    setPendingInitialPrompt("conv_other", { text: "elsewhere", skill: null });
    stop();
    setPendingInitialPrompt("conv_listened", { text: "second", skill: null });
    expect(heard).toEqual(["conv_listened"]);
    expect(consumePendingInitialPrompt("conv_listened")?.text).toBe("first");
    expect(consumePendingInitialPrompt("conv_listened")?.text).toBe("second");
    expect(consumePendingInitialPrompt("conv_other")).toEqual({ text: "elsewhere", skill: null });
  });

  it("ignores a blank prompt so a blank message never auto-sends", () => {
    setPendingInitialPrompt("conv_blank", { text: "", skill: null });
    // Nothing was stored, so the consume reads null.
    expect(consumePendingInitialPrompt("conv_blank")).toBeNull();
  });

  it("queues an image-only draft (blank text, attached files) intact", () => {
    // The server-first create path (pending custom agent) stashes the
    // first message here instead of sending it optimistically. Blank
    // text must NOT drop the prompt when files are attached — the
    // landing composer's submit gate counts files as content, so the
    // transport has to as well or the image silently vanishes and the
    // session starts without its first message.
    const file = new File(["x"], "screenshot.png", { type: "image/png" });
    setPendingInitialPrompt("conv_img", { text: "", skill: null, files: [file] });
    // The consume returns the exact File objects: they become the
    // input_image blocks of the auto-sent first message.
    expect(consumePendingInitialPrompt("conv_img")).toEqual({
      text: "",
      skill: null,
      files: [file],
    });
    // Read-once still holds for the image-only shape.
    expect(consumePendingInitialPrompt("conv_img")).toBeNull();
  });

  it("still ignores a blank prompt with an explicitly empty files array", () => {
    // files: [] is "no attachments", not content — the blank guard must
    // treat it exactly like an absent files field.
    setPendingInitialPrompt("conv_blank_files", { text: "", skill: null, files: [] });
    expect(consumePendingInitialPrompt("conv_blank_files")).toBeNull();
  });

  it("keys prompts by conversation id so they don't cross sessions", () => {
    setPendingInitialPrompt("conv_a", { text: "prompt for A", skill: null });
    setPendingInitialPrompt("conv_b", { text: "prompt for B", skill: null });
    // Each conversation consumes only its own prompt.
    expect(consumePendingInitialPrompt("conv_b")).toEqual({ text: "prompt for B", skill: null });
    expect(consumePendingInitialPrompt("conv_a")).toEqual({ text: "prompt for A", skill: null });
  });

  it("carries a matched skill invocation through intact", () => {
    // The skill payload is what makes ChatPage's auto-send post a
    // slash_command instead of a plain message — if it's dropped or
    // mutated in transit, the first message regresses to literal
    // "/name" text reaching the agent.
    setPendingInitialPrompt("conv_skill", {
      text: "/review-pr 123 focus on auth",
      skill: { name: "review-pr", args: "123 focus on auth" },
    });
    expect(consumePendingInitialPrompt("conv_skill")).toEqual({
      text: "/review-pr 123 focus on auth",
      skill: { name: "review-pr", args: "123 focus on auth" },
    });
  });
});

describe("chatStore — live delta streaming (claude-native)", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];

  /** A FrameScheduler whose pending flush the test fires by hand. */
  function manualScheduler(): { scheduler: FrameScheduler; fire: () => void } {
    let cb: (() => void) | null = null;
    return {
      scheduler: {
        schedule: (c) => {
          cb = c;
        },
        cancel: () => {
          cb = null;
        },
      },
      fire: () => {
        const c = cb;
        cb = null;
        if (c) c();
      },
    };
  }

  /** One `response.output_text.delta` frame carrying native streaming ids. */
  function nativeDelta(messageId: string, index: number, delta: string, final: boolean): string {
    return sse("response.output_text.delta", { delta, message_id: messageId, index, final });
  }

  /** A finalized assistant message `output_item.done` frame. */
  function messageDone(
    itemId: string,
    responseId: string,
    text: string,
    messageId?: string,
  ): string {
    return sse("response.output_item.done", {
      ...(messageId !== undefined ? { message_id: messageId } : {}),
      item: {
        type: "message",
        role: "assistant",
        id: itemId,
        response_id: responseId,
        content: [{ type: "output_text", text }],
      },
    });
  }

  /** An MCP-shape elicitation/approval request frame. */
  function elicitationReq(id: string): string {
    return sse("response.elicitation_request", {
      elicitation_id: id,
      params: {
        mode: "form",
        message: "approve?",
        phase: "tool_call_approval",
        policy_name: "pol",
        content_preview: "",
      },
    });
  }

  function startPump(conversationId: string): {
    sink: ReturnType<typeof pushableStream>;
    controller: AbortController;
    manual: ReturnType<typeof manualScheduler>;
  } {
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      conversationId,
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );
    return { sink, controller, manual };
  }

  /** The single provisional `live:*` preview block, or undefined. */
  function provisional(): Extract<AnyBlock, { type: "text_done" }> | undefined {
    return useChatStore
      .getState()
      .blocks.find(
        (b): b is Extract<AnyBlock, { type: "text_done" }> =>
          b.type === "text_done" && b.ctx.itemId?.startsWith("live:") === true,
      );
  }

  it("streams into a provisional block in `blocks`, not a separate lane", async () => {
    useChatStore.setState({
      conversationId: "conv_live",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "Hello ", false));
    sink.push(nativeDelta("m1", 1, "world", true));
    await tick();

    // The streamed text lands as ONE provisional text block in `blocks`
    // (keyed live:m1), accumulating the chunks — so it renders in-order
    // with later committed blocks. If it regressed to a separate lane or
    // the reducer's response-scoped path, this would be absent or a
    // stray text_chunk would appear.
    const prov = provisional();
    expect(prov?.ctx.itemId).toBe("live:m1");
    expect(prov?.fullText).toBe("Hello world");
    expect(useChatStore.getState().blocks.filter((b) => b.type === "text_chunk")).toEqual([]);

    controller.abort();
  });

  it("keeps every chunk in order when a frame's chunks commit together", async () => {
    useChatStore.setState({
      conversationId: "conv_live_order",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller, manual } = startPump("conv_live_order");
    sink.push(sse("response.created", { id: "resp_o", status: "in_progress", output: [] }));
    const chunks = ["# Title\n\n", "- one ", "- two ", "```py\n", "x = 1\n", "```\n"];
    chunks.forEach((chunk, index) => sink.push(nativeDelta("m1", index, chunk, false)));
    await tick();
    manual.fire();

    expect(provisional()).toMatchObject({
      fullText: chunks.join(""),
      streamIndex: chunks.length - 1,
      hasCodeBlocks: true,
    });
    expect(provisional()?.previewInterrupted).toBeUndefined();

    sink.push(nativeDelta("m1", chunks.length, "done", true));
    await tick();
    expect(provisional()?.fullText).toBe(`${chunks.join("")}done`);
    controller.abort();
  });

  it("commits a frame's later chunks in one store update", async () => {
    useChatStore.setState({
      conversationId: "conv_live_frame",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller, manual } = startPump("conv_live_frame");
    sink.push(nativeDelta("m1", 0, "a ", false));
    await tick();
    // The first chunk paints without waiting for a frame.
    expect(provisional()?.fullText).toBe("a ");

    let commits = 0;
    const unsubscribe = useChatStore.subscribe(() => {
      commits += 1;
    });
    for (const [index, chunk] of ["b ", "c ", "d "].entries()) {
      sink.push(nativeDelta("m1", index + 1, chunk, false));
    }
    await tick();
    expect(commits).toBe(0);
    manual.fire();
    unsubscribe();
    expect(commits).toBe(1);
    expect(provisional()?.fullText).toBe("a b c d ");
    controller.abort();
  });

  it("lands buffered chunks before the authoritative item replaces the preview", async () => {
    useChatStore.setState({
      conversationId: "conv_live_buffered_done",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller, manual } = startPump("conv_live_buffered_done");
    sink.push(sse("response.created", { id: "resp_d", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "one ", false));
    sink.push(nativeDelta("m1", 1, "two ", false));
    sink.push(nativeDelta("m1", 2, "three", false));
    const seen: string[] = [];
    const unsubscribe = useChatStore.subscribe(() => {
      const text = provisional()?.fullText;
      if (text !== undefined) seen.push(text);
    });
    sink.push(messageDone("ci_1", "resp_d", "one two three", "m1"));
    await tick();
    manual.fire();
    unsubscribe();

    // The buffered chunks land before the item, which replaces the preview
    // without a later frame recreating it.
    expect(seen).toContain("one two three");
    expect(provisional()).toBeUndefined();
    const text = useChatStore.getState().blocks.filter((b) => b.type === "text_done");
    expect(text).toHaveLength(1);
    expect(text[0]).toMatchObject({ ctx: { itemId: "ci_1" }, fullText: "one two three" });
    controller.abort();
  });

  it("shows the text before an approval card without waiting for a frame", async () => {
    useChatStore.setState({
      conversationId: "conv_live_card",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live_card");
    sink.push(sse("response.created", { id: "resp_c", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "a ", false));
    sink.push(nativeDelta("m1", 1, "b ", false));
    sink.push(nativeDelta("m1", 2, "c ", false));
    sink.push(elicitationReq("elicit_card"));
    await tick();

    // No frame has fired: the card's arrival alone must land the text before it.
    const blocks = useChatStore.getState().blocks;
    const textAt = blocks.findIndex((b) => b.ctx.itemId === "live:m1");
    const cardAt = blocks.findIndex((b) => b.type === "elicitation");
    expect(provisional()?.fullText).toBe("a b c ");
    expect(cardAt).toBeGreaterThan(-1);
    expect(textAt).toBeLessThan(cardAt);
    controller.abort();
  });

  it("never lands a released conversation's chunks in the one bound after it", async () => {
    useChatStore.setState({
      conversationId: "conv_live_released",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller, manual } = startPump("conv_live_released");
    sink.push(sse("response.created", { id: "resp_r", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "a ", false));
    sink.push(nativeDelta("m1", 1, "b ", false));
    await tick();

    conversationRegistry.release("conv_live_released");
    useChatStore.setState({ conversationId: "conv_live_next", blocks: [] });
    manual.fire();
    controller.abort();
    await tick();

    expect(useChatStore.getState().conversationId).toBe("conv_live_next");
    expect(provisional()).toBeUndefined();
  });

  it("marks a skipped native chunk until the authoritative message arrives", async () => {
    useChatStore.setState({
      conversationId: "conv_live_gap",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live_gap");
    sink.push(nativeDelta("m1", 0, "first ", false));
    sink.push(nativeDelta("m1", 2, "third", true));
    await tick();
    expect(provisional()).toMatchObject({
      fullText: "first third",
      streamIndex: 2,
      previewInterrupted: true,
    });

    sink.push(messageDone("ci_1", "resp_l", "first second third"));
    await tick();
    expect(provisional()).toBeUndefined();
    expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === "ci_1")).toBe(true);
    controller.abort();
  });

  it("replaces interrupted native text with a fetched canonical item on completion", async () => {
    const id = "conv_live_replacement";
    useChatStore.setState({ conversationId: id, blocks: [], isNativeTerminalSession: true });
    const canonical: ConversationItem = {
      ...assistantMessage("resp_l", "first missing last"),
      id: "ci_1",
    };
    seedSessionItems(id, [canonical]);
    let itemFetches = 0;
    const normalFetch = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).startsWith(`/v1/sessions/${id}/items`)) itemFetches += 1;
      return normalFetch(input, init);
    });
    const { sink, controller } = startPump(id);

    sink.push(nativeDelta("m1", 0, "first ", false));
    sink.push(nativeDelta("m1", 2, "last", true));
    await tick();
    expect(provisional()?.previewInterrupted).toBe(true);
    sink.push(messageDone("ci_1", "resp_l", "first missing last"));
    await tick();
    await tick();

    expect(itemFetches).toBeGreaterThan(0);
    expect(provisional()).toBeUndefined();
    const text = useChatStore.getState().blocks.filter((b) => b.type === "text_done");
    expect(text).toHaveLength(1);
    expect(text[0]).toMatchObject({ ctx: { itemId: "ci_1" }, fullText: "first missing last" });
    sink.push(nativeDelta("m1", 3, " late", true));
    await tick();
    expect(provisional()).toBeUndefined();
    controller.abort();
  });

  it("does not guess which interrupted preview a completed item belongs to", async () => {
    useChatStore.setState({
      conversationId: "conv_ambiguous_native",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller, manual } = startPump("conv_ambiguous_native");
    for (const messageId of ["m1", "m2"]) {
      sink.push(nativeDelta(messageId, 0, `${messageId} prefix `, false));
      sink.push(nativeDelta(messageId, 2, "tail", true));
    }
    await tick();
    expect(
      useChatStore.getState().blocks.filter((b) => b.type === "text_done" && b.previewInterrupted),
    ).toHaveLength(2);

    sink.push(messageDone("ci_1", "resp_l", "canonical first"));
    await tick();
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(["ci_1"]);
    sink.push(messageDone("ci_2", "resp_l", "canonical second"));
    await tick();
    manual.fire();
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(["ci_1", "ci_2"]);
    controller.abort();
  });

  it("removes the preview interruption notice when the session fails", () => {
    const preview: TextDone = {
      type: "text_done",
      ctx: {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "live:m1",
        itemId: "live:m1",
      },
      fullText: "partial",
      hasCodeBlocks: false,
      previewInterrupted: true,
    };
    useChatStore.setState({
      conversationId: "conv_preview_failed",
      blocks: [preview],
      isNativeTerminalSession: true,
    });

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_preview_failed",
      status: "failed",
    });
    const updated = useChatStore.getState().blocks[0] as TextDone;
    expect(updated.previewInterrupted).toBe(false);
  });

  it("drops the first preview chunk when its authoritative item arrived first", async () => {
    useChatStore.setState({
      conversationId: "conv_live_late",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live_late");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(messageDone("ci_1", "resp_l", "Hello world", "m1"));
    await tick();

    sink.push(nativeDelta("m1", 0, "Hello world", true));
    await tick();

    expect(provisional()).toBeUndefined();
    const dones = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done");
    expect(dones.map((b) => b.ctx.itemId)).toEqual(["ci_1"]);
    expect(dones[0]!.fullText).toBe("Hello world");

    controller.abort();
  });

  it("gives the provisional the LIVE TURN's response id so it shares that bubble", async () => {
    // `walkBubbles` groups by response id, so a synthetic preview id split
    // one native turn into several fragment bubbles while streaming that
    // merged back into one on reload — the turn rendered differently live
    // vs. reloaded, and the shifting fragment boundaries made the "Worked
    // for" fold flicker on codex. The preview must join the live turn.
    useChatStore.setState({
      conversationId: "conv_live_rid",
      blocks: [],
      isNativeTerminalSession: true,
      activeResponse: { responseId: "codex_turn_1", state: "streaming", error: null },
    });
    const { sink, controller } = startPump("conv_live_rid");

    sink.push(nativeDelta("m1", 0, "Checking the CLI", true));
    await tick();

    const prov = provisional();
    expect(prov?.ctx.itemId).toBe("live:m1");
    expect(prov?.ctx.responseId).toBe("codex_turn_1");

    controller.abort();
  });

  it("keeps the synthetic response id when no turn is tracked", async () => {
    // A preview that lands before any turn id is known keeps its own id, so
    // it can't be grouped into an unrelated bubble.
    useChatStore.setState({
      conversationId: "conv_live_norid",
      blocks: [],
      isNativeTerminalSession: true,
      activeResponse: null,
    });
    const { sink, controller } = startPump("conv_live_norid");

    sink.push(nativeDelta("m9", 0, "early chunk", true));
    await tick();

    const prov = provisional();
    expect(prov?.ctx.itemId).toBe("live:m9");
    expect(prov?.ctx.responseId).toBe("live:m9");

    controller.abort();
  });

  it("drops the provisional before processing the authoritative item", async () => {
    useChatStore.setState({
      conversationId: "conv_live2",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live2");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "Hello world", true));
    await tick();
    expect(provisional()?.ctx.itemId).toBe("live:m1");

    sink.push(messageDone("ci_1", "resp_l", "Hello world"));
    await tick();

    // The provisional is gone and the authoritative text_done (real item
    // id) is the only assistant text — no duplicate. If the cleanup
    // regressed, both live:m1 and ci_1 would render.
    expect(provisional()).toBeUndefined();
    const dones = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done");
    expect(dones).toHaveLength(1);
    expect(dones[0]!.ctx.itemId).toBe("ci_1");
    expect(dones[0]!.fullText).toBe("Hello world");

    // A preview POST can time out client-side but still reach the server
    // after the durable item. It must not recreate a trailing live bubble.
    sink.push(nativeDelta("m1", 1, " late", true));
    await tick();
    expect(provisional()).toBeUndefined();
    expect(
      useChatStore
        .getState()
        .blocks.filter((b) => b.type === "text_done")
        .map((b) => b.ctx.itemId),
    ).toEqual(["ci_1"]);

    controller.abort();
  });

  it("removes the provisional preview when the authoritative item was already committed", async () => {
    // Race: a snapshot merge (reconnect/rebind) inserts the real
    // assistant item into `blocks` while its `live:*` preview is still
    // on screen. When the authoritative output_item.done then arrives on
    // the stream, the generic item-id dedup skips it — pre-fix, the
    // replacement path never ran and BOTH the real item and the preview
    // stayed rendered (duplicate assistant text, preview at the tail).
    useChatStore.setState({
      conversationId: "conv_live3",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live3");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "Hello world", true));
    await tick();
    expect(provisional()?.ctx.itemId).toBe("live:m1");

    // Snapshot merge lands the committed copy while the preview renders.
    useChatStore.setState((s) => ({
      blocks: [
        ...s.blocks,
        {
          type: "text_done",
          ctx: {
            agent: null,
            depth: 0,
            turn: 0,
            timestamp: 0,
            responseId: "resp_l",
            itemId: "ci_1",
          },
          fullText: "Hello world",
          hasCodeBlocks: false,
        },
      ],
    }));

    sink.push(messageDone("ci_1", "resp_l", "Hello world"));
    await tick();

    // Exactly one rendering: the committed item. The preview is removed.
    expect(provisional()).toBeUndefined();
    const dones = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done");
    expect(dones.map((b) => b.ctx.itemId)).toEqual(["ci_1"]);
    expect(dones[0]!.fullText).toBe("Hello world");

    controller.abort();
  });

  it("does not double-render pi-native text when the harness response completes before the deltas", async () => {
    // Faithful replay of a real pi-native turn (captured from a live
    // `omnigent pi` server). The harness PiNativeExecutor completes its
    // Omnigent response the instant it enqueues the user message — so
    // `response.in_progress` + `response.completed` arrive BEFORE Pi's
    // extension streams the assistant text deltas and the authoritative
    // item. The early `response.completed` (response_end) is the missing
    // ingredient the other tests never exercised.
    useChatStore.setState({
      conversationId: "conv_pi",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_pi");

    // Harness turn opens and immediately completes (enqueue → TurnComplete).
    sink.push(
      sse("response.in_progress", {
        id: "resp_harness",
        status: "in_progress",
        model: "pi-native-ui",
        output: [],
      }),
    );
    sink.push(
      sse("response.completed", {
        id: "resp_harness",
        status: "completed",
        model: "pi-native-ui",
        output: [],
      }),
    );
    await tick();

    // Pi then streams the assistant text and posts the authoritative item.
    sink.push(nativeDelta("pi-turn-0:msg:0", 0, "PONG", false));
    sink.push(nativeDelta("pi-turn-0:msg:0", 1, "", true));
    await tick();
    sink.push(messageDone("msg_real", "pi-turn-0", "PONG"));
    await tick();

    // The provisional preview must be removed — exactly one
    // assistant text bubble, not the preview AND the authoritative item.
    expect(provisional()).toBeUndefined();
    const dones = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done");
    expect(dones.map((b) => b.ctx.itemId)).toEqual(["msg_real"]);
    expect(dones).toHaveLength(1);

    controller.abort();
  });

  it("keeps an interrupted native partial item marked cancelled", async () => {
    useChatStore.setState({
      conversationId: "conv_interrupt",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_interrupt");

    sink.push(
      sse("session.status", {
        type: "session.status",
        conversation_id: "conv_interrupt",
        status: "running",
        response_id: "codex_turn_123",
      }),
    );
    sink.push(nativeDelta("codex-stream-1", 0, "partial answer", false));
    sink.push(
      sse("session.interrupted", {
        type: "session.interrupted",
        data: { requested_at: 1704067200, response_id: "codex_turn_123" },
      }),
    );
    sink.push(messageDone("ci_partial", "codex_turn_123", "partial answer"));
    sink.push(
      sse("session.status", {
        type: "session.status",
        conversation_id: "conv_interrupt",
        status: "idle",
        response_id: "codex_turn_123",
      }),
    );
    await tick();

    const state = useChatStore.getState();
    const textBlocks = state.blocks.filter(
      (b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done",
    );
    expect(textBlocks).toHaveLength(1);
    expect(textBlocks[0]!.ctx.itemId).toBe("ci_partial");
    expect(textBlocks[0]!.fullText).toBe("partial answer");
    expect(state.activeResponse).toEqual({
      responseId: "codex_turn_123",
      state: "cancelled",
      error: null,
      completedAt: expect.any(Number),
    });
    expect(state.interruptedResponseIds).toEqual(["codex_turn_123"]);
    useChatStore.setState({ activeResponse: null });
    const settledState = useChatStore.getState();
    const bubbles = buildBubbles(
      settledState.blocks,
      settledState.activeResponse,
      undefined,
      settledState.interruptedResponseIds,
    );
    expect(bubbles).toHaveLength(1);
    expect(bubbles[0]).toMatchObject({
      kind: "assistant",
      responseId: "codex_turn_123",
      lifecycle: "cancelled",
    });

    controller.abort();
  });

  it("removes the preview and handles its done item in normal arrival order", async () => {
    useChatStore.setState({
      conversationId: "conv_live3",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live3");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "Let me check that.", true));
    await tick();
    // Elicitation arrives BEFORE the authoritative text_done (the
    // permission hook fires faster than the transcript poll).
    sink.push(elicitationReq("elicit_1"));
    await tick();

    const idxOf = (pred: (b: AnyBlock) => boolean) =>
      useChatStore.getState().blocks.findIndex(pred);
    const previewIdx = idxOf((b) => b.ctx.itemId === "live:m1");
    const elicitIdx = idxOf((b) => b.type === "elicitation");
    expect(previewIdx).toBeGreaterThanOrEqual(0);
    expect(elicitIdx).toBeGreaterThanOrEqual(0);
    // Streamed text precedes the elicitation in block (== render) order.
    expect(previewIdx).toBeLessThan(elicitIdx);

    // The committed item follows the normal reducer path after the preview
    // is removed, so its position reflects the done event's arrival.
    sink.push(messageDone("ci_1", "resp_l", "Let me check that."));
    await tick();
    const textIdx = idxOf((b) => b.ctx.itemId === "ci_1");
    const elicitIdx2 = idxOf((b) => b.type === "elicitation");
    expect(textIdx).toBeGreaterThanOrEqual(0);
    expect(textIdx).toBeGreaterThan(elicitIdx2);
    expect(provisional()).toBeUndefined();

    controller.abort();
  });

  it("reconciles each preview independently across a multi-message turn", async () => {
    useChatStore.setState({
      conversationId: "conv_live4",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live4");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "first", true));
    await tick();
    sink.push(messageDone("ci_1", "resp_l", "first"));
    await tick();
    // m1 committed, no provisional left.
    expect(provisional()).toBeUndefined();
    // Second message streams after a tool/gap.
    sink.push(nativeDelta("m2", 0, "second", false));
    await tick();

    // m2 is the only in-flight preview (FIFO cleanup took m1, not m2).
    expect(provisional()?.ctx.itemId).toBe("live:m2");
    expect(provisional()?.fullText).toBe("second");
    const dones = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_done" }> => b.type === "text_done");
    // m1 committed (ci_1) + m2 provisional (live:m2).
    expect(dones.map((b) => b.ctx.itemId)).toEqual(["ci_1", "live:m2"]);

    controller.abort();
  });

  it("drops an unfinalized provisional on response_end (interrupt / drop)", async () => {
    useChatStore.setState({
      conversationId: "conv_live5",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const { sink, controller } = startPump("conv_live5");

    sink.push(sse("response.created", { id: "resp_l", status: "in_progress", output: [] }));
    sink.push(nativeDelta("m1", 0, "partial answer", false));
    await tick();
    expect(provisional()?.ctx.itemId).toBe("live:m1");

    // Turn ends with no committed item for m1 (interrupt before the
    // partial transcript record was forwarded).
    sink.push(sse("response.completed", { id: "resp_l", status: "completed", output: [] }));
    await tick();
    expect(provisional()).toBeUndefined();

    // A late chunk for the interrupted message must stay dropped after the
    // terminal cleanup rather than reappearing after the completed turn.
    sink.push(nativeDelta("m1", 1, " stale", true));
    await tick();
    expect(provisional()).toBeUndefined();

    sink.close();
    await tick();
    await tick();

    // The dangling preview is dropped — no forever-streaming bubble.
    expect(provisional()).toBeUndefined();

    controller.abort();
  });
});

describe("chatStore — setCostControlMode", () => {
  it("optimistically flips, PATCHes the wire field, and keeps the server's canonical value", async () => {
    seedSession("conv_cc", []);
    await useChatStore.getState().switchTo("conv_cc");
    // Fresh session: unset → spec default.
    expect(useChatStore.getState().costControlModeOverride).toBeNull();

    const settled = useChatStore.getState().setCostControlMode("on");
    // The flip is visible synchronously, before the PATCH resolves —
    // the optimistic half of the contract (instant pill feedback).
    expect(useChatStore.getState().costControlModeOverride).toBe("on");
    await settled;

    // The PATCH carried the snake_case wire field with the picked value.
    // A missing call (or a camelCase field) means the toggle is local-only
    // and a reload would silently lose the user's choice.
    const patchCall = fetchMock.mock.calls.find(([u, init]) => {
      const url = typeof u === "string" ? u : (u as URL | Request).toString();
      return (
        url === "/v1/sessions/conv_cc" && (init as RequestInit | undefined)?.method === "PATCH"
      );
    });
    expect(patchCall).toBeDefined();
    const body = JSON.parse((patchCall![1] as RequestInit).body as string);
    expect(body).toEqual({ cost_control_mode_override: "on" });
    // Settled state is the server echo, proving the canonical refresh ran.
    expect(useChatStore.getState().costControlModeOverride).toBe("on");
  });

  it("clears the pinned model when routing is turned on (mutual exclusion)", async () => {
    // A session pinned to a model (e.g. Opus from the picker) must drop that
    // pin when routing is enabled — otherwise `model_override` wins and the
    // judge never runs. The clear rides in the SAME PATCH as the toggle.
    seedSession("conv_cc_model", []);
    await useChatStore.getState().switchTo("conv_cc_model");
    useChatStore.setState({ sessionModelOverride: "claude-opus-4-7" });

    // The optimistic clear is visible before the PATCH resolves.
    const settled = useChatStore.getState().setCostControlMode("on");
    expect(useChatStore.getState().sessionModelOverride).toBeNull();
    await settled;

    const patchCall = fetchMock.mock.calls.find(([u, init]) => {
      const url = typeof u === "string" ? u : (u as URL | Request).toString();
      return (
        url === "/v1/sessions/conv_cc_model" &&
        (init as RequestInit | undefined)?.method === "PATCH"
      );
    });
    expect(patchCall).toBeDefined();
    // One PATCH carries BOTH the toggle and the model clear ("default" alias).
    expect(JSON.parse((patchCall![1] as RequestInit).body as string)).toEqual({
      cost_control_mode_override: "on",
      model_override: "default",
    });
  });

  it("does NOT clear the model when routing is turned on but nothing is pinned", async () => {
    // A model-less session (e.g. SDK) must not emit a spurious model clear —
    // that would fire a redundant model_change and a bogus "changed to none".
    seedSession("conv_cc_nomodel", []);
    await useChatStore.getState().switchTo("conv_cc_nomodel");
    expect(useChatStore.getState().sessionModelOverride).toBeNull();

    await useChatStore.getState().setCostControlMode("on");

    const patchCall = fetchMock.mock.calls.find(([u, init]) => {
      const url = typeof u === "string" ? u : (u as URL | Request).toString();
      return (
        url === "/v1/sessions/conv_cc_nomodel" &&
        (init as RequestInit | undefined)?.method === "PATCH"
      );
    });
    expect(patchCall).toBeDefined();
    expect(JSON.parse((patchCall![1] as RequestInit).body as string)).toEqual({
      cost_control_mode_override: "on",
    });
  });

  it("sends an explicit null on clear and settles back to unset", async () => {
    seedSession("conv_cc2", []);
    sessionCostControlOverrides.set("conv_cc2", "off");
    await useChatStore.getState().switchTo("conv_cc2");
    expect(useChatStore.getState().costControlModeOverride).toBe("off");

    await useChatStore.getState().setCostControlMode(null);

    const patches = fetchMock.mock.calls.filter(([u, init]) => {
      const url = typeof u === "string" ? u : (u as URL | Request).toString();
      return (
        url === "/v1/sessions/conv_cc2" && (init as RequestInit | undefined)?.method === "PATCH"
      );
    });
    // Exactly one PATCH, carrying a JSON null — the server's clear signal
    // for this field ("off" is a real value, so no clear alias exists).
    expect(patches).toHaveLength(1);
    expect(JSON.parse((patches[0]![1] as RequestInit).body as string)).toEqual({
      cost_control_mode_override: null,
    });
    expect(useChatStore.getState().costControlModeOverride).toBeNull();
  });

  it("rolls back the optimistic flip when the PATCH fails", async () => {
    seedSession("conv_cc3", []);
    await useChatStore.getState().switchTo("conv_cc3");

    fetchMock.mockImplementationOnce((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_cc3" && init?.method === "PATCH") {
        return mockResponse({ error: { message: "boom" } }, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    await expect(useChatStore.getState().setCostControlMode("on")).rejects.toThrow();
    // Back to the pre-toggle value: the pill must not claim a state the
    // server never persisted (it would silently diverge from the snapshot).
    expect(useChatStore.getState().costControlModeOverride).toBeNull();
  });

  it("rolls back on the toggling conversation when the failure outlives a switch", async () => {
    // The rollback used to be skipped entirely once the user switched away, on
    // the assumption that leaving destroyed the state. It doesn't any more: the
    // conversation stays live, so returning to it showed the optimistic value
    // the server had rejected, permanently.
    seedSession("conv_cc_bg", []);
    seedSession("conv_cc_fg", []);
    await useChatStore.getState().switchTo("conv_cc_bg");

    let failPatch: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_cc_bg" && init?.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          failPatch = () =>
            resolve(mockResponse({ error: { message: "boom" } }, { ok: false, status: 500 }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const toggling = useChatStore.getState().setCostControlMode("on");
    await tick();
    expect(conversationRegistry.peek("conv_cc_bg")!.getState().costControlModeOverride).toBe("on");

    await useChatStore.getState().switchTo("conv_cc_fg");
    failPatch!();
    await expect(toggling).rejects.toThrow();

    // The rejected optimistic flip is gone from the conversation that owns it...
    expect(conversationRegistry.peek("conv_cc_bg")!.getState().costControlModeOverride).toBeNull();
    // ...and the visible conversation was never touched.
    expect(useChatStore.getState().costControlModeOverride).toBeNull();
  });

  it("hydrates from the session snapshot on bind and resets on switch-away", async () => {
    seedSession("conv_cc4", []);
    seedSession("conv_cc5", []);
    sessionCostControlOverrides.set("conv_cc4", "on");

    await useChatStore.getState().switchTo("conv_cc4");
    // Snapshot hydration: the persisted switch lands in store state, so the
    // pill shows the session's real mode on cold load (not the default).
    expect(useChatStore.getState().costControlModeOverride).toBe("on");

    await useChatStore.getState().switchTo("conv_cc5");
    // Session-scoped (NOT a sticky pick): a session without the override
    // reads unset, proving switchTo reset + `?? null` hydration.
    expect(useChatStore.getState().costControlModeOverride).toBeNull();
  });

  it("no-ops without an active conversation", async () => {
    useChatStore.setState({ conversationId: null });
    await useChatStore.getState().setCostControlMode("on");
    // No PATCH was issued — there is no session row to write to.
    const patches = fetchMock.mock.calls.filter(
      ([, init]) => (init as RequestInit | undefined)?.method === "PATCH",
    );
    expect(patches).toHaveLength(0);
  });
});

describe("chatStore — setSubagentRouting", () => {
  /** The session PATCHes issued against `sessionId`, newest last. */
  function patchBodies(sessionId: string): unknown[] {
    return fetchMock.mock.calls
      .filter(([u, init]) => {
        const url = typeof u === "string" ? u : (u as URL | Request).toString();
        return (
          url === `/v1/sessions/${sessionId}` &&
          (init as RequestInit | undefined)?.method === "PATCH"
        );
      })
      .map(([, init]) => JSON.parse((init as RequestInit).body as string));
  }

  it("optimistically writes, PATCHes the wire field, and keeps the server's value", async () => {
    seedSession("conv_sr", []);
    await useChatStore.getState().switchTo("conv_sr");
    // Fresh session: unset, which reads as Default (sub-agents unrouted).
    expect(useChatStore.getState().subagentRoutingOverride).toBeNull();

    const settled = useChatStore.getState().setSubagentRouting("on");
    expect(useChatStore.getState().subagentRoutingOverride).toBe("on");
    await settled;

    expect(patchBodies("conv_sr")).toEqual([{ subagent_routing_override: "on" }]);
    expect(useChatStore.getState().subagentRoutingOverride).toBe("on");
  });

  it("never touches the session's own model or cost switch", async () => {
    // This knob governs the sub-agents' models, so it must not drag the
    // parent's `model_override` / routing switch along the way.
    seedSession("conv_sr2", []);
    await useChatStore.getState().switchTo("conv_sr2");
    useChatStore.setState({ sessionModelOverride: "claude-opus-4-7" });

    await useChatStore.getState().setSubagentRouting("on");

    expect(patchBodies("conv_sr2")).toEqual([{ subagent_routing_override: "on" }]);
    expect(useChatStore.getState().sessionModelOverride).toBe("claude-opus-4-7");
    expect(useChatStore.getState().costControlModeOverride).toBeNull();
  });

  it("rolls back the optimistic write when the PATCH fails", async () => {
    seedSession("conv_sr3", []);
    await useChatStore.getState().switchTo("conv_sr3");

    fetchMock.mockImplementationOnce((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_sr3" && init?.method === "PATCH") {
        return mockResponse({ error: { message: "boom" } }, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    await expect(useChatStore.getState().setSubagentRouting("on")).rejects.toThrow();
    // Back to unset: the row must not claim a state the server never persisted.
    expect(useChatStore.getState().subagentRoutingOverride).toBeNull();
  });

  it("hydrates from the session snapshot on bind and resets on switch-away", async () => {
    seedSession("conv_sr4", []);
    seedSession("conv_sr5", []);
    sessionSubagentRoutingOverrides.set("conv_sr4", "off");

    await useChatStore.getState().switchTo("conv_sr4");
    expect(useChatStore.getState().subagentRoutingOverride).toBe("off");

    await useChatStore.getState().switchTo("conv_sr5");
    // Session-scoped: a session with no override reads back as unset.
    expect(useChatStore.getState().subagentRoutingOverride).toBeNull();
  });

  it("no-ops without an active conversation", async () => {
    useChatStore.setState({ conversationId: null });
    await useChatStore.getState().setSubagentRouting("on");
    const patches = fetchMock.mock.calls.filter(
      ([, init]) => (init as RequestInit | undefined)?.method === "PATCH",
    );
    expect(patches).toHaveLength(0);
  });
});

// Nothing pushes a routing-switch change to the client, so a control that only
// ever read the bind-time snapshot would keep showing a stale value (the
// "Default shown while 'on' is stored" mismatch). These pin the re-read.
describe("chatStore — refreshSessionOverrides", () => {
  it("re-reads both routing switches from the server", async () => {
    seedSession("conv_ro", []);
    await useChatStore.getState().switchTo("conv_ro");
    expect(useChatStore.getState().subagentRoutingOverride).toBeNull();
    expect(useChatStore.getState().costControlModeOverride).toBeNull();

    // Changed out of band (another tab / the CLI), so the store is now stale.
    sessionSubagentRoutingOverrides.set("conv_ro", "on");
    sessionCostControlOverrides.set("conv_ro", "on");
    await useChatStore.getState().refreshSessionOverrides();

    expect(useChatStore.getState().subagentRoutingOverride).toBe("on");
    expect(useChatStore.getState().costControlModeOverride).toBe("on");
  });

  it("reads a cleared override back as inherit", async () => {
    seedSession("conv_ro2", []);
    sessionSubagentRoutingOverrides.set("conv_ro2", "off");
    await useChatStore.getState().switchTo("conv_ro2");
    expect(useChatStore.getState().subagentRoutingOverride).toBe("off");

    sessionSubagentRoutingOverrides.delete("conv_ro2");
    await useChatStore.getState().refreshSessionOverrides();

    expect(useChatStore.getState().subagentRoutingOverride).toBeNull();
  });

  it("keeps the current values when the snapshot fetch fails", async () => {
    seedSession("conv_ro3", []);
    sessionSubagentRoutingOverrides.set("conv_ro3", "on");
    await useChatStore.getState().switchTo("conv_ro3");

    fetchMock.mockImplementationOnce(() =>
      mockResponse({ error: { message: "boom" } }, { ok: false, status: 500 }),
    );
    await useChatStore.getState().refreshSessionOverrides();

    // A blip must not read as "no override" — that would silently flip the
    // row to Inherit and let a Save write it back.
    expect(useChatStore.getState().subagentRoutingOverride).toBe("on");
  });

  it("no-ops without an active conversation", async () => {
    useChatStore.setState({ conversationId: null });
    await useChatStore.getState().refreshSessionOverrides();
    expect(useChatStore.getState().subagentRoutingOverride).toBeNull();
  });
});

// Elicitations are keyed by elicitationId, never itemId (they are not
// persisted conversation items), so neither the reconnect item backfill
// nor the itemId dedupe can see them. These tests cover the dedicated
// elicitation recovery paths: cards surviving a transport drop, prompts
// that fired or resolved while the socket was dead, and the server's
// same-id re-publish on every harness re-park (severed long-poll
// retries reuse their id).
describe("chatStore — elicitations across stream drops and re-publishes", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof startStreamPump>[2];
  const getState = useChatStore.getState as unknown as Parameters<typeof startStreamPump>[3];

  /** Route `/stream` opens to controllable sinks; everything else hits the
   *  default handler. Duplicated from the reconnect-loop describe for
   *  fixture locality. */
  function routeStreamOpens(): StreamSink[] {
    const sinks: StreamSink[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
        const sink = pushableStream();
        sinks.push(sink);
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return defaultFetchHandler(input, init);
    });
    return sinks;
  }

  /** Raw `pending_elicitations` snapshot entry for one parked prompt —
   *  the shape the server's in-memory index serves on GET /v1/sessions/{id}. */
  function pendingElicitationRaw(id: string, message: string): Record<string, unknown> {
    return {
      type: "response.elicitation_request",
      elicitation_id: id,
      params: {
        mode: "form",
        message,
        requestedSchema: null,
        phase: "tool_call_approval",
        policy_name: "test_policy",
        content_preview: "",
      },
    };
  }

  /** The live SSE frame for the same prompt. */
  function elicitationReqFrame(id: string, message: string): string {
    return sse("response.elicitation_request", {
      elicitation_id: id,
      params: {
        mode: "form",
        message,
        phase: "tool_call_approval",
        policy_name: "test_policy",
        content_preview: "",
      },
    });
  }

  function codexCommandReqFrame(id: string, command: string, prefix: string[]): string {
    return sse("response.elicitation_request", {
      elicitation_id: id,
      params: {
        mode: "form",
        message: `Codex wants to run ${command}`,
        phase: "codex_command_approval",
        policy_name: "codex_native_command_approval",
        content_preview: "",
        command,
        execpolicy_amendment: prefix,
        approval_request_fingerprint: command,
      },
    });
  }

  function elicitationCards(): ElicitationBlock[] {
    return useChatStore
      .getState()
      .blocks.filter((b): b is ElicitationBlock => b.type === "elicitation");
  }

  /** Hold every elicitation resolve POST until the returned release runs. */
  function holdElicitationResolves(): () => void {
    const route = fetchMock.getMockImplementation()!;
    let release!: () => void;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/elicitations\/[^/]+\/resolve$/.test(url)) await held;
      return route(input, init);
    });
    return release;
  }

  /** Drain the pump + reconcile's sequential await chain under fake timers. */
  async function drainAsync(turns = 25): Promise<void> {
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < turns; i += 1) {
      await vi.advanceTimersByTimeAsync(1);
    }
    /* oxlint-enable no-await-in-loop */
  }

  /** Open the stream-pump loop for `id` and drain until the first sink exists. */
  async function openLoop(id: string): Promise<{
    sinks: StreamSink[];
    controller: AbortController;
    loop: Promise<void>;
  }> {
    const sinks = routeStreamOpens();
    const controller = new AbortController();
    useChatStore.setState({ conversationId: id, abortController: controller });
    const loop = startStreamPump(id, controller, setState, getState);
    await drainAsync();
    expect(sinks).toHaveLength(1);
    return { sinks, controller, loop };
  }

  /** End the loop cleanly: [DONE] on the newest sink, then await it. */
  async function closeLoop(sinks: StreamSink[], loop: Promise<void>): Promise<void> {
    const last = sinks[sinks.length - 1]!;
    last.push("data: [DONE]\n\n");
    last.close();
    await drainAsync(2);
    await loop;
  }

  /** End the loop via teardown-style abort: the error() unblocks the
   *  pump's parked read so the awaited loop can actually exit. */
  async function abortLoop(
    sinks: StreamSink[],
    controller: AbortController,
    loop: Promise<void>,
  ): Promise<void> {
    controller.abort();
    sinks[sinks.length - 1]!.error();
    await drainAsync(2);
    await loop;
  }

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("updates one Kiro card through sending, retry and receipt, without reviving it", async () => {
    seedSession("conv_kiro_updates", []);
    const { sinks, loop } = await openLoop("conv_kiro_updates");
    const publish = (state: string, attempt: string) => {
      const raw = pendingElicitationRaw("elic_kiro", "Approve?");
      raw.params = {
        ...(raw.params as Record<string, unknown>),
        native_delivery: { state, attempt, action: "accept" },
      };
      sinks[0]!.push(sse("response.elicitation_request", raw));
    };
    publish("ready", "first");
    publish("sending", "first");
    await drainAsync();
    expect(elicitationCards()).toHaveLength(1);
    expect(elicitationCards()[0]).toMatchObject({
      status: "pending",
      nativeDelivery: { state: "sending" },
    });
    publish("unconfirmed", "second");
    await drainAsync();
    expect(elicitationCards()).toHaveLength(1);
    expect(elicitationCards()[0]!.nativeDelivery?.attempt).toBe("second");
    sinks[0]!.push(sse("response.elicitation_resolved", { elicitation_id: "elic_kiro" }));
    await drainAsync();
    publish("unconfirmed", "second");
    await drainAsync();
    expect(elicitationCards()[0]!.status).toBe("responded");
    await closeLoop(sinks, loop);
  });

  it.each(["live", "snapshot", "missed-expiration"])(
    "recovers an expired Kiro request via %s, but never a confirmed request",
    async (recovery) => {
      const sid = "conv_kiro_recovery";
      const eid = "elic_kiro_recovery";
      seedSession(sid, []);
      const { sinks, controller, loop } = await openLoop(sid);
      const raw = pendingElicitationRaw(eid, "Approve?");
      raw.params = {
        ...(raw.params as Record<string, unknown>),
        native_delivery: { state: "sending", attempt: "old", action: "decline" },
      };
      sinks.at(-1)!.push(sse("response.elicitation_request", raw));
      await drainAsync();
      if (recovery === "missed-expiration") {
        seedPendingElicitations(sid, []);
        sinks.at(-1)!.error();
      } else {
        sinks
          .at(-1)!
          .push(
            sse("response.elicitation_resolved", { elicitation_id: eid, reason: "unanswered" }),
          );
      }
      await drainAsync();
      expect(elicitationCards()[0]!.status).toBe("responded");
      const delivery = { state: "unconfirmed", attempt: "recovered", action: "decline" };
      raw.params = { ...(raw.params as Record<string, unknown>), native_delivery: delivery };
      if (recovery === "live") {
        sinks.at(-1)!.push(sse("response.elicitation_request", raw));
      } else {
        seedPendingElicitations(sid, [raw]);
        sinks.at(-1)!.error();
      }
      await drainAsync();
      expect(elicitationCards()).toHaveLength(1);
      expect(elicitationCards()[0]).toMatchObject({
        status: "pending",
        response: null,
        nativeDelivery: delivery,
      });
      // Confirmation can arrive after cleanup, before the next re-publish.
      sinks
        .at(-1)!
        .push(sse("response.elicitation_resolved", { elicitation_id: eid, reason: "unanswered" }));
      sinks.at(-1)!.push(sse("response.elicitation_resolved", { elicitation_id: eid }));
      await drainAsync();
      sinks.at(-1)!.push(sse("response.elicitation_request", raw));
      await drainAsync();
      expect(elicitationCards()[0]!.status).toBe("responded");
      sinks.at(-1)!.push(elicitationReqFrame(eid, "Stale request without delivery metadata"));
      await drainAsync();
      expect(elicitationCards()[0]!.status).toBe("responded");
      seedPendingElicitations(sid, [raw]);
      sinks.at(-1)!.error();
      await drainAsync();
      expect(elicitationCards()[0]!.status).toBe("responded");
      await abortLoop(sinks, controller, loop);
    },
  );

  it("keeps a pending mid-turn ApprovalCard across a transport drop", async () => {
    seedSession("conv_keep", []);
    // The server still has the prompt parked: its snapshot lists it.
    seedPendingElicitations("conv_keep", [pendingElicitationRaw("elic_keep", "Approve run?")]);
    const { sinks, loop } = await openLoop("conv_keep");

    // Mid-turn: the card is an itemId-less block under the active
    // responseId — exactly the shape dropEphemeralInFlightBlocks targets.
    sinks[0]!.push(sse("response.created", { id: "resp_T", status: "in_progress", output: [] }));
    sinks[0]!.push(elicitationReqFrame("elic_keep", "Approve run?"));
    await drainAsync();
    expect(elicitationCards()).toHaveLength(1);

    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const cards = elicitationCards();
    // Exactly one pending card. 0 = the reconnect's ephemeral-block drop
    // deleted the card and nothing restored it (the pre-fix bug: the
    // prompt was unanswerable until a page refresh). 2 = the reconcile
    // replay appended the snapshot's copy without deduping by
    // elicitationId against the surviving card.
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.message).toBe("Approve run?");

    await closeLoop(sinks, loop);
  });

  it("renders a prompt that fired while the stream was down", async () => {
    seedSession("conv_gapfire", []);
    const { sinks, loop } = await openLoop("conv_gapfire");
    expect(elicitationCards()).toEqual([]);

    // The prompt fires during the gap: its SSE event went into the dead
    // socket, so it exists only in the snapshot's pending list.
    seedPendingElicitations("conv_gapfire", [pendingElicitationRaw("elic_gap", "Approve gap op?")]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const cards = elicitationCards();
    // The reconcile must synthesize the card from the snapshot — items
    // can't resupply it (elicitations are never items), and the SSE
    // stream has no elicitation replay. Empty = the pre-fix bug.
    expect(cards).toHaveLength(1);
    expect(cards[0]!.elicitationId).toBe("elic_gap");
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.message).toBe("Approve gap op?");
    // Gap-fired prompts land at the bottom of the chat — the same
    // position the live stream would have given them.
    expect(useChatStore.getState().blocks.at(-1)!.type).toBe("elicitation");

    await closeLoop(sinks, loop);
  });

  it("flips a card resolved during the gap to Resolved elsewhere", async () => {
    seedSession("conv_gapres", []);
    seedPendingElicitations("conv_gapres", [
      pendingElicitationRaw("elic_res", "Approve soon-resolved?"),
    ]);
    const { sinks, loop } = await openLoop("conv_gapres");

    sinks[0]!.push(elicitationReqFrame("elic_res", "Approve soon-resolved?"));
    await drainAsync();
    expect(elicitationCards()[0]!.status).toBe("pending");

    // Answered elsewhere during the gap: the resolved event fired into
    // the dead socket and the snapshot no longer lists the prompt.
    seedPendingElicitations("conv_gapres", []);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    // The reconcile mirrors the missed elicitation_resolved event by
    // flipping the card to "Resolved elsewhere". If this fails with the
    // card left "pending", it stayed a dead prompt whose Approve button
    // would 404 against the already-cleared parked future.
    expect(cards[0]!.status).toBe("responded");
    expect(cards[0]!.response).toEqual({ action: "auto_resolved" });

    await closeLoop(sinks, loop);
  });

  it("keeps a question draft when a later snapshot reopens the card", async () => {
    const reopened = pendingElicitationRaw("elic_reopen", "Pick a region?");
    seedSession("conv_gapreopen", []);
    seedPendingElicitations("conv_gapreopen", [reopened]);
    const { sinks, loop } = await openLoop("conv_gapreopen");
    sinks[0]!.push(elicitationReqFrame("elic_reopen", "Pick a region?"));
    await drainAsync();
    saveRegionDraft("elic_reopen");

    seedPendingElicitations("conv_gapreopen", []);
    sinks[0]!.error();
    await drainAsync();
    expect(elicitationCards()[0]!.response).toEqual({ action: "auto_resolved" });

    seedPendingElicitations("conv_gapreopen", [reopened]);
    sinks[1]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(3);
    expect(elicitationCards()[0]!.status).toBe("pending");
    expect(getAskUserQuestionDraft("elic_reopen", regionSignature)).toBeDefined();

    await closeLoop(sinks, loop);
  });

  it("does not duplicate a card when the server re-publishes the same id", async () => {
    seedSession("conv_dup", []);
    const { sinks, controller, loop } = await openLoop("conv_dup");

    // A severed harness wait re-parks and re-publishes the SAME id; a
    // connected client receives both copies on one healthy stream.
    sinks[0]!.push(elicitationReqFrame("elic_dup", "Approve once?"));
    await drainAsync();
    sinks[0]!.push(elicitationReqFrame("elic_dup", "Approve once?"));
    await drainAsync();

    const cards = elicitationCards();
    // One card, still answerable. 2 = the pre-fix bug: every ~5min
    // re-park behind a proxy appended another copy of the same prompt.
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.message).toBe("Approve once?");

    await abortLoop(sinks, controller, loop);
  });

  it("revives an auto-resolved card when its prompt re-parks with the same id", async () => {
    seedSession("conv_revive", []);
    const { sinks, controller, loop } = await openLoop("conv_revive");

    sinks[0]!.push(elicitationReqFrame("elic_rev", "Approve revived?"));
    await drainAsync();
    saveRegionDraft("elic_rev");
    // The deferred clear fired before the harness retry re-parked: the
    // card flips to "Resolved elsewhere" without a user verdict.
    sinks[0]!.push(sse("response.elicitation_resolved", { elicitation_id: "elic_rev" }));
    await drainAsync();
    expect(elicitationCards()[0]!.response).toEqual({ action: "auto_resolved" });

    // The retry re-parks and re-publishes: the prompt is waiting again.
    sinks[0]!.push(elicitationReqFrame("elic_rev", "Approve revived?"));
    await drainAsync();

    const cards = elicitationCards();
    // The existing card is revived in place — answerable again, no
    // duplicate. Stuck at auto_resolved = the user can never answer the
    // re-parked prompt; 2 cards = revive appended instead of flipping.
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.response).toBeNull();
    expect(getAskUserQuestionDraft("elic_rev", regionSignature)).toBeDefined();

    await abortLoop(sinks, controller, loop);
  });

  it.each(["pending", "auto_resolved", "responded"] as const)(
    "replaces a reused Codex command card with the current request (%s)",
    async (priorStatus) => {
      seedSession("conv_codex_reuse", []);
      const { sinks, controller, loop } = await openLoop("conv_codex_reuse");

      sinks[0]!.push(codexCommandReqFrame("elic_reused", "python -m pytest", ["python", "-m"]));
      await drainAsync();
      if (priorStatus === "auto_resolved") {
        sinks[0]!.push(sse("response.elicitation_resolved", { elicitation_id: "elic_reused" }));
        await drainAsync();
      } else if (priorStatus === "responded") {
        await useChatStore.getState().submitApproval("elic_reused", "accept");
      }

      sinks[0]!.push(codexCommandReqFrame("elic_reused", "sh -c new-command", ["sh", "-c"]));
      await drainAsync();

      const cards = elicitationCards();
      expect(cards).toHaveLength(1);
      expect(cards[0]!.status).toBe("pending");
      expect(cards[0]!.codexCommand).toMatchObject({
        command: "sh -c new-command",
        execPolicyAmendment: ["sh", "-c"],
        requestFingerprint: "sh -c new-command",
      });

      await abortLoop(sinks, controller, loop);
    },
  );

  it("does not clobber an in-flight user verdict with a re-publish", async () => {
    seedSession("conv_verdict", []);
    const { sinks, controller, loop } = await openLoop("conv_verdict");
    const releaseResolves = holdElicitationResolves();

    sinks[0]!.push(elicitationReqFrame("elic_v", "Approve verdict?"));
    await drainAsync();
    const submitted = useChatStore.getState().submitApproval("elic_v", "accept");
    await drainAsync();
    expect(elicitationCards()[0]!.response?.action).toBe("accept");

    // A re-publish racing the verdict POST may predate the server receiving
    // the verdict, so it must not re-open the card; submitApproval owns
    // rolling back its own optimistic flip if the POST fails.
    sinks[0]!.push(elicitationReqFrame("elic_v", "Approve verdict?"));
    await drainAsync();

    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("responded");
    expect(cards[0]!.response?.action).toBe("accept");

    // The verdict arrived: once the POST returns, a fresh snapshot no longer
    // lists the prompt, so the card stays answered.
    releaseResolves();
    await submitted;
    await drainAsync();
    expect(elicitationCards()[0]!.status).toBe("responded");
    expect(elicitationCards()[0]!.response?.action).toBe("accept");

    await abortLoop(sinks, controller, loop);
  });

  it("rechecks a re-publish ignored during the verdict POST once it returns", async () => {
    seedSession("conv_suppressed", []);
    seedPendingElicitations("conv_suppressed", [
      pendingElicitationRaw("elic_sup", "Pick an option?"),
    ]);
    const { sinks, controller, loop } = await openLoop("conv_suppressed");
    sinks[0]!.push(elicitationReqFrame("elic_sup", "Pick an option?"));
    await drainAsync();

    const releaseResolves = holdElicitationResolves();
    const submitted = useChatStore.getState().submitApproval("elic_sup", "decline");
    await drainAsync();
    // Ignored for now: the verdict may not have reached the server yet.
    sinks[0]!.push(elicitationReqFrame("elic_sup", "Pick an option?"));
    await drainAsync();
    expect(elicitationCards()[0]!.status).toBe("responded");

    // The POST returns and a fresh snapshot still lists the prompt, so the
    // verdict never reached the hook; no further re-publish arrives.
    releaseResolves();
    await submitted;
    await drainAsync();

    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.response).toBeNull();

    await abortLoop(sinks, controller, loop);
  });

  it("revives an answered card when its prompt re-publishes after the verdict POST", async () => {
    seedSession("conv_lost_verdict", []);
    const { sinks, controller, loop } = await openLoop("conv_lost_verdict");

    sinks[0]!.push(elicitationReqFrame("elic_lost", "Pick an option?"));
    await drainAsync();
    await useChatStore.getState().submitApproval("elic_lost", "decline");
    expect(elicitationCards()[0]!.response?.action).toBe("decline");

    // The server adopts a stored verdict before re-publishing, so a
    // re-publish after the POST returned means the verdict never reached
    // the waiting hook (it landed on a replica with no waiter). Ids can
    // recur, so this one carries a different request.
    sinks[0]!.push(elicitationReqFrame("elic_lost", "Pick another option?"));
    await drainAsync();

    const cards = elicitationCards();
    // Answerable again, in place. Left "responded" = the prompt the agent
    // is still blocked on has no card the user can answer.
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.response).toBeNull();
    // The reopened card shows the request an answer would now approve.
    expect(cards[0]!.message).toBe("Pick another option?");

    await abortLoop(sinks, controller, loop);
  });

  it("keeps an answered card closed when reconnect could join an older snapshot request", async () => {
    seedSession("conv_old_snapshot", []);
    seedPendingElicitations("conv_old_snapshot", [
      pendingElicitationRaw("elic_old", "Pick an option?"),
    ]);
    const { sinks, loop } = await openLoop("conv_old_snapshot");
    sinks[0]!.push(elicitationReqFrame("elic_old", "Pick an option?"));
    await drainAsync();

    // A shared session request starts while the prompt is pending, and its
    // response (still listing the prompt) is held.
    const releaseSnapshot = holdNextSessionSnapshot("conv_old_snapshot");
    const olderRequest = client
      .fetchQuery({
        queryKey: ["session", "conv_old_snapshot"],
        queryFn: () => getSessionSlim("conv_old_snapshot"),
        staleTime: 0,
      })
      .catch(() => undefined);
    await drainAsync();

    // The answer is accepted and the server clears the prompt.
    await useChatStore.getState().submitApproval("elic_old", "decline");
    seedPendingElicitations("conv_old_snapshot", []);

    // Reconnect while the older request is still in flight, then let it return.
    sinks[0]!.error();
    await drainAsync();
    releaseSnapshot();
    await olderRequest;
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // Reopened = the reconcile used the older snapshot, which predates the answer.
    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("responded");
    expect(cards[0]!.response?.action).toBe("decline");

    await closeLoop(sinks, loop);
  });

  it.each([
    { order: "starts during the verdict POST", reconnectFirst: false },
    { order: "starts first and ends during the verdict POST", reconnectFirst: true },
  ])(
    "rechecks an answered card after its verdict POST when a reconnect $order",
    async ({ reconnectFirst }) => {
      const id = reconnectFirst ? "conv_overlap" : "conv_recheck";
      seedSession(id, []);
      seedPendingElicitations(id, [pendingElicitationRaw("elic_recheck", "Pick an option?")]);
      const { sinks, loop } = await openLoop(id);
      sinks[0]!.push(elicitationReqFrame("elic_recheck", "Pick an option?"));
      await drainAsync();

      // Either way, the reconnect sees the prompt still pending while the
      // verdict POST is in flight, so it must leave the card answered: the
      // verdict may not have arrived yet.
      const releaseSnapshot = reconnectFirst ? holdNextSessionSnapshot(id) : undefined;
      if (reconnectFirst) {
        sinks[0]!.error();
        await drainAsync();
      }
      const releaseResolves = holdElicitationResolves();
      const submitted = useChatStore.getState().submitApproval("elic_recheck", "decline");
      await drainAsync();
      if (reconnectFirst) {
        releaseSnapshot!();
      } else {
        sinks[0]!.error();
      }
      await drainAsync();
      expect(sinks).toHaveLength(2);
      expect(elicitationCards()[0]!.status).toBe("responded");

      // The POST returns and the prompt is still parked (the verdict never
      // reached the hook). The card reopens with no further stream event.
      releaseResolves();
      await submitted;
      await drainAsync();

      const cards = elicitationCards();
      expect(cards).toHaveLength(1);
      expect(cards[0]!.status).toBe("pending");
      expect(cards[0]!.response).toBeNull();

      await closeLoop(sinks, loop);
    },
  );

  it("keeps a newer answer when an older recheck's snapshot returns late", async () => {
    seedSession("conv_newer_answer", []);
    seedPendingElicitations("conv_newer_answer", [
      pendingElicitationRaw("elic_na", "Pick an option?"),
    ]);
    const { sinks, controller, loop } = await openLoop("conv_newer_answer");
    sinks[0]!.push(elicitationReqFrame("elic_na", "Pick an option?"));
    await drainAsync();

    // Answer 1: a re-publish arrives during its POST, so a recheck runs
    // once it returns. That recheck's snapshot (still pending) is held.
    const releaseResolves = holdElicitationResolves();
    const first = useChatStore.getState().submitApproval("elic_na", "decline");
    await drainAsync();
    sinks[0]!.push(elicitationReqFrame("elic_na", "Pick an option?"));
    await drainAsync();
    const releaseSnapshot = holdNextSessionSnapshot("conv_newer_answer");
    releaseResolves();
    await first;
    await drainAsync();

    // A live re-publish reopens the card, and answer 2 completes.
    sinks[0]!.push(elicitationReqFrame("elic_na", "Pick an option?"));
    await drainAsync();
    expect(elicitationCards()[0]!.status).toBe("pending");
    await useChatStore.getState().submitApproval("elic_na", "accept");
    await drainAsync();

    // The old snapshot returns with no resolution event in between.
    releaseSnapshot();
    await drainAsync();

    // Reopened = the stale recheck erased answer 2.
    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("responded");
    expect(cards[0]!.response?.action).toBe("accept");

    await abortLoop(sinks, controller, loop);
  });

  it("keeps a rechecked card answered when the prompt resolves during the recheck", async () => {
    seedSession("conv_recheck_resolved", []);
    seedPendingElicitations("conv_recheck_resolved", [
      pendingElicitationRaw("elic_rr", "Pick an option?"),
    ]);
    const { sinks, loop } = await openLoop("conv_recheck_resolved");
    sinks[0]!.push(elicitationReqFrame("elic_rr", "Pick an option?"));
    await drainAsync();

    const releaseResolves = holdElicitationResolves();
    const submitted = useChatStore.getState().submitApproval("elic_rr", "decline");
    await drainAsync();
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    // The POST returns; the recheck's snapshot is read while the prompt is
    // still parked, then the prompt resolves before that snapshot arrives.
    const releaseSnapshot = holdNextSessionSnapshot("conv_recheck_resolved");
    releaseResolves();
    await submitted;
    await drainAsync();
    // The server drops a prompt from its pending list before publishing its
    // resolution, so later snapshots no longer list it.
    seedPendingElicitations("conv_recheck_resolved", []);
    sinks[1]!.push(sse("response.elicitation_resolved", { elicitation_id: "elic_rr" }));
    await drainAsync();
    releaseSnapshot();
    await drainAsync();

    // Reopened = the recheck trusted a snapshot that predates the resolution.
    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("responded");
    expect(cards[0]!.response?.action).toBe("decline");

    await closeLoop(sinks, loop);
  });

  it("keeps an answered card closed when the prompt resolves during the reconnect", async () => {
    seedSession("conv_gap_resolved", []);
    seedPendingElicitations("conv_gap_resolved", [
      pendingElicitationRaw("elic_gr", "Pick an option?"),
    ]);
    const { sinks, loop } = await openLoop("conv_gap_resolved");
    sinks[0]!.push(elicitationReqFrame("elic_gr", "Pick an option?"));
    await drainAsync();
    await useChatStore.getState().submitApproval("elic_gr", "decline");

    // The reconnect's snapshot is read while the prompt is still parked, then
    // the prompt resolves on the new stream before that snapshot arrives.
    const releaseSnapshot = holdNextSessionSnapshot("conv_gap_resolved");
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);
    // The server drops a prompt from its pending list before publishing its
    // resolution, so later snapshots no longer list it.
    seedPendingElicitations("conv_gap_resolved", []);
    sinks[1]!.push(sse("response.elicitation_resolved", { elicitation_id: "elic_gr" }));
    await drainAsync();
    releaseSnapshot();
    await drainAsync();

    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("responded");
    expect(cards[0]!.response?.action).toBe("decline");

    await closeLoop(sinks, loop);
  });

  it("revives an answered card the reconnect snapshot still lists", async () => {
    seedSession("conv_lost_gap", []);
    seedPendingElicitations("conv_lost_gap", [
      pendingElicitationRaw("elic_gap_lost", "Pick an option?"),
    ]);
    const { sinks, loop } = await openLoop("conv_lost_gap");

    sinks[0]!.push(elicitationReqFrame("elic_gap_lost", "Pick an option?"));
    await drainAsync();
    await useChatStore.getState().submitApproval("elic_gap_lost", "decline");
    expect(elicitationCards()[0]!.response?.action).toBe("decline");

    // The stream drops; a prompt re-parked during the gap under the same
    // id (with a different request), so the snapshot lists it after the
    // verdict POST returned.
    seedPendingElicitations("conv_lost_gap", [
      pendingElicitationRaw("elic_gap_lost", "Pick another option?"),
    ]);
    sinks[0]!.error();
    await drainAsync();
    expect(sinks).toHaveLength(2);

    const cards = elicitationCards();
    expect(cards).toHaveLength(1);
    expect(cards[0]!.status).toBe("pending");
    expect(cards[0]!.response).toBeNull();
    expect(cards[0]!.message).toBe("Pick another option?");

    await closeLoop(sinks, loop);
  });
});

describe("chatStore — policy deny renders once", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];

  function manualSched() {
    let cb: (() => void) | null = null;
    return {
      scheduler: {
        schedule: (c: () => void) => {
          cb = c;
        },
        cancel: () => {
          cb = null;
        },
      } as FrameScheduler,
      fire: () => {
        const c = cb;
        cb = null;
        if (c) c();
      },
    };
  }

  function denyCount(): number {
    return useChatStore
      .getState()
      .blocks.filter(
        (b) => b.type === "text_done" && (b as TextDone).fullText.includes("Denied by policy"),
      ).length;
  }

  async function run(denyData: Record<string, unknown>): Promise<number> {
    useChatStore.setState({ conversationId: "conv_deny", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualSched();
    void pumpStreamEvents(
      "conv_deny",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );
    // Message 2 denied — server publishes the sentinel.
    sink.push(sse("response.output_text.delta", denyData));
    await tick();
    manual.fire();
    await tick();
    // Message 3 submitted → next response starts (the switch that doubled it).
    sink.push(sse("response.created", { id: "resp_2", status: "in_progress", output: [] }));
    sink.push(
      sse("response.output_text.delta", {
        delta: "Hello there friend",
        message_id: "m_reply",
        index: 0,
      }),
    );
    await tick();
    manual.fire();
    await tick();
    const n = denyCount();
    controller.abort();
    return n;
  }

  it("renders once when the deny carries a message_id", async () => {
    // A deny stamped with a stable message_id folds into a single
    // live-preview block and survives the next response switch as one bubble
    // (the server stamps one for every session — native and non-native).
    expect(
      await run({ delta: "[Denied by policy: over budget]", message_id: "deny_abc", index: 0 }),
    ).toBe(1);
  });

  it("keeps the deny visible after its terminal response.completed", async () => {
    // Full server sequence for an input-phase deny: the sentinel delta (a
    // `live:` provisional preview), the committed item as
    // `response.output_item.done` (carrying the persisted itemId), then the
    // terminal `response.completed`. The terminal sweeps unfinalized `live:`
    // previews; the commit event upgrades the deny to a durable, itemId-keyed
    // `text_done` block that survives the sweep (and, being itemId-keyed, a
    // reconnect and a refresh too). Without it the deny vanished until a
    // refresh re-hydrated the persisted item.
    const sentinel = "[Denied by policy: over budget]";
    // Non-native session: the committed item reconciles via the itemId-stamp
    // path (not the native-terminal provisional-replace path).
    useChatStore.setState({
      conversationId: "conv_deny2",
      blocks: [],
      isNativeTerminalSession: false,
    });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualSched();
    void pumpStreamEvents(
      "conv_deny2",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );
    sink.push(
      sse("response.output_text.delta", {
        delta: sentinel,
        message_id: "deny_xyz",
        index: 0,
      }),
    );
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "msg_deny_1",
          type: "message",
          role: "assistant",
          response_id: "deny_resp_1",
          content: [{ type: "output_text", text: sentinel }],
        },
      }),
    );
    sink.push(
      sse("response.completed", {
        id: "deny_term",
        status: "completed",
        output: [
          {
            type: "message",
            role: "assistant",
            content: [{ type: "output_text", text: sentinel }],
          },
        ],
      }),
    );
    await tick();
    manual.fire();
    await tick();
    const denyBlocks = useChatStore
      .getState()
      .blocks.filter(
        (b) => b.type === "text_done" && (b as TextDone).fullText.includes("Denied by policy"),
      );
    controller.abort();
    // Exactly one durable deny block survives the terminal sweep, keyed by
    // the persisted itemId (not a swept `live:` provisional id).
    expect(denyBlocks).toHaveLength(1);
    expect(denyBlocks[0]!.ctx.itemId).toBe("msg_deny_1");
  });

  it("keeps the deny visible on a native-terminal session", async () => {
    // Same server sequence as the non-native case, but on a native-terminal
    // session the committed `text_done` first removes the `live:` provisional,
    // then follows the normal committed-item path. Both paths must yield
    // exactly one durable, itemId-keyed deny block.
    const sentinel = "[Denied by policy: over budget]";
    useChatStore.setState({
      conversationId: "conv_deny3",
      blocks: [],
      isNativeTerminalSession: true,
    });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualSched();
    void pumpStreamEvents(
      "conv_deny3",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );
    sink.push(
      sse("response.output_text.delta", {
        delta: sentinel,
        message_id: "deny_native",
        index: 0,
      }),
    );
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "msg_deny_native",
          type: "message",
          role: "assistant",
          response_id: "deny_resp_native",
          content: [{ type: "output_text", text: sentinel }],
        },
      }),
    );
    sink.push(
      sse("response.completed", {
        id: "deny_term",
        status: "completed",
        output: [
          {
            type: "message",
            role: "assistant",
            content: [{ type: "output_text", text: sentinel }],
          },
        ],
      }),
    );
    await tick();
    manual.fire();
    await tick();
    const denyBlocks = useChatStore
      .getState()
      .blocks.filter(
        (b) => b.type === "text_done" && (b as TextDone).fullText.includes("Denied by policy"),
      );
    controller.abort();
    // The in-place replace leaves exactly one deny block, keyed by the
    // persisted itemId — no swept `live:` provisional, no duplicate.
    expect(denyBlocks).toHaveLength(1);
    expect(denyBlocks[0]!.ctx.itemId).toBe("msg_deny_native");
  });
});

describe("chatStore — client-side message queue", () => {
  it.each([
    ...["codex-native", "claude-sdk", "pi-native"].flatMap((harness) =>
      ["foreground", "background", "evicted", "stranded"].map((mode) => [harness, mode]),
    ),
    ["claude-sdk", "steered"],
    ["pi-native", "steered"],
  ])(
    "queues %s compact as a control and holds the next message until idle (%s)",
    async (harness, mode) => {
      const background = mode !== "foreground" && mode !== "steered";
      const id = "conv_compact";
      seedSession(id, []);
      fetchMock.mockImplementation(async (input, init) => {
        const response = defaultFetchHandler(input as RequestInfo, init as RequestInit);
        if (String(input).split("?")[0] === `/v1/sessions/${id}` && !init?.method) {
          return mockResponse({ ...(await response.json()), harness });
        }
        return response;
      });
      await useChatStore.getState().switchTo(id);
      useChatStore.setState({
        sessionHarness: harness,
        status: "streaming",
        sessionStatus: "running",
      });
      useChatStore.getState().enqueueMessage("/compact");
      useChatStore.getState().enqueueMessage("after compact");
      const queued = useChatStore.getState().queuedMessages;
      const toastError = vi.spyOn(toast, "error").mockReturnValue("compact-busy");
      onTestFinished(() => toastError.mockRestore());
      if (harness === "codex-native") {
        useChatStore.getState().steerMessage(queued[0]!.queueId);
        expect(toastError).toHaveBeenCalledExactlyOnceWith(
          "Compact is disabled while a chat is in progress",
          { richColors: true },
        );
        toastError.mockClear();
        useChatStore.getState().steerAllQueuedMessages(id);
        expect(toastError).toHaveBeenCalledExactlyOnceWith(
          "Compact is disabled while a chat is in progress",
          { richColors: true },
        );
        expect(useChatStore.getState().queuedMessages).toEqual(queued);
      }

      if (mode !== "steered") {
        handleSessionEvent({ type: "session_status", conversationId: id, status: "idle" });
      }
      if (background) {
        seedSession("conv_other", []);
        await useChatStore.getState().switchTo("conv_other");
        seedConversationsCache([conv(id, "idle"), conv("conv_other", "idle")]);
        if (mode === "evicted") releaseConversation(id);
      }
      const flush = () =>
        background
          ? useChatStore.getState().flushBackgroundQueues()
          : useChatStore.getState().maybeFlushQueuedHead();
      const posts = () =>
        fetchMock.mock.calls
          .filter(
            ([u, init]) =>
              u === `/v1/sessions/${id}/events` && (init as RequestInit)?.method === "POST",
          )
          .map(([, init]) => JSON.parse((init as RequestInit).body as string));
      if (mode === "background") {
        const entry = conversationRegistry.peek(id)!;
        entry.setState({ status: "idle", sessionStatus: "running" });
        flush();
        expect(useChatStore.getState().queuedMessages).toEqual(queued);
        entry.setState({ sessionStatus: "idle" });
      }
      const beforeFlush = Date.now();
      if (mode === "stranded") {
        conversationRegistry.peek(id)!.setState({
          status: "streaming",
          sendLatchedAt: beforeFlush - 10 * 60_000,
        });
      }
      if (mode === "steered") {
        useChatStore.getState().steerMessage(queued[0]!.queueId);
      } else {
        flush();
      }
      await tick();
      expect(posts()).toEqual([{ type: "compact", data: {} }]);
      if (harness !== "codex-native") expect(toastError).not.toHaveBeenCalled();
      if (mode !== "steered") {
        expect(conversationRegistry.peek(id)!.getState().sendLatchedAt).toBeGreaterThanOrEqual(
          beforeFlush,
        );
      }
      expect(conversationRegistry.peek(id)!.getState().pendingUserMessages).toEqual([]);
      flush();
      await tick();
      expect(posts()).toHaveLength(1);
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["after compact"]);
      handleSessionEvent(
        {
          type: "session_status",
          conversationId: id,
          status: "running",
          responseId: "compact_turn",
        },
        id,
      );
      handleSessionEvent(
        {
          type: "session_status",
          conversationId: id,
          status: "idle",
          responseId: "compact_turn",
        },
        id,
      );
      flush();
      await tick();
      expect(posts().map((p) => p.type)).toEqual(["compact", "message"]);
      expect(posts()[1].data.content).toEqual([{ type: "input_text", text: "after compact" }]);
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    },
  );

  it.each(["none", "confirmed", "rejected", "detached"])(
    "drains a side-chat queue after its turn and settings save settle (%s)",
    async (settings) => {
      bindConversationForTest("conv_main", {
        boundAgentId: "agent_main",
        sessionStatus: "running",
      });
      const side = conversationRegistry.acquire("conv_side");
      side.setState({ boundAgentId: "agent_side", sessionStatus: "running" });
      seedConversationsCache([conv("conv_main", "running"), conv("conv_side", "idle")]);
      const posts = (id: string) =>
        fetchMock.mock.calls
          .filter(
            ([u, init]) =>
              u === `/v1/sessions/${id}/events` && (init as RequestInit)?.method === "POST",
          )
          .map(([, init]) => JSON.parse((init as RequestInit).body as string));

      useChatStore.getState().enqueueMessage("side follow-up", undefined, undefined, "conv_side");
      expect(useChatStore.getState().queuedMessages).toEqual([
        expect.objectContaining({
          text: "side follow-up",
          conversationId: "conv_side",
          agentId: "agent_side",
        }),
      ]);
      // The side chat's entry owns this queue, not the sidebar-driven background flush.
      useChatStore.getState().flushBackgroundQueues();
      await tick();
      expect(posts("conv_side")).toEqual([]);

      let settle: (() => void) | undefined;
      const saving =
        settings === "none"
          ? undefined
          : client
              .getMutationCache()
              .build(client, {
                mutationKey: sideChatSettingsMutationKey("conv_side"),
                mutationFn: () =>
                  new Promise<void>((resolve, reject) => {
                    settle = () =>
                      settings === "rejected" ? reject(new Error("Settings refused")) : resolve();
                  }),
              })
              .execute(undefined)
              .catch(() => undefined);
      await tick();
      side.setState({ sessionStatus: "idle" });
      if (settings === "detached") conversationRegistry.release("conv_side");
      if (saving) {
        useChatStore.getState().flushBackgroundQueues();
        const queued = useChatStore.getState().queuedMessages[0]!;
        useChatStore.getState().steerMessage(queued.queueId);
        useChatStore.getState().steerAllQueuedMessages("conv_side");
        await tick();
        expect(posts("conv_side")).toEqual([]);
        expect(useChatStore.getState().queuedMessages).toHaveLength(1);
        settle!();
        await saving;
      }
      await tick();
      expect(posts("conv_side")).toEqual([
        expect.objectContaining({
          type: "message",
          data: expect.objectContaining({
            content: [{ type: "input_text", text: "side follow-up" }],
          }),
        }),
      ]);
      expect(posts("conv_main")).toEqual([]);
      expect(useChatStore.getState().queuedMessages).toEqual([]);
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    },
  );

  it("drains an idle side chat's queue when a held head is released", async () => {
    bindConversationForTest("conv_main", { boundAgentId: "agent_main" });
    const side = conversationRegistry.acquire("conv_side");
    side.setState({ boundAgentId: "agent_side", sessionStatus: "running" });
    useChatStore.getState().enqueueMessage("held follow-up", undefined, undefined, "conv_side");
    useChatStore.setState((s) => ({
      queuedMessages: s.queuedMessages.map((m) => ({ ...m, waitingForHost: true })),
    }));
    side.setState({ sessionStatus: "idle" });
    await tick();
    const sidePosts = () =>
      fetchMock.mock.calls.filter(
        ([u, init]) =>
          u === "/v1/sessions/conv_side/events" && (init as RequestInit)?.method === "POST",
      );
    expect(sidePosts()).toEqual([]);

    // The release only edits the app-global queue, never the side chat's entry.
    useChatStore.getState().releaseHostHeldMessages("conv_side");
    await tick();
    expect(sidePosts()).toHaveLength(1);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("restores a taken side-chat queue ahead of newer follow-ups and drains it", async () => {
    bindConversationForTest("conv_main", { boundAgentId: "agent_main" });
    const side = conversationRegistry.acquire("conv_side");
    side.setState({ boundAgentId: "agent_side", sessionStatus: "running" });
    useChatStore.getState().enqueueMessage("first follow-up", undefined, undefined, "conv_side");
    const taken = useChatStore.getState().clearQueuedMessages("conv_side");
    await tick();
    useChatStore.setState((s) => ({
      queuedMessages: [
        ...s.queuedMessages,
        { queueId: "q_newer", text: "newer follow-up", conversationId: "conv_side" },
      ],
    }));

    useChatStore.getState().restoreQueuedMessages(taken);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "first follow-up",
      "newer follow-up",
    ]);
    side.setState({ sessionStatus: "idle" });
    await tick();
    const sidePosts = fetchMock.mock.calls.filter(
      ([u, init]) =>
        u === "/v1/sessions/conv_side/events" && (init as RequestInit)?.method === "POST",
    );
    expect(sidePosts).toHaveLength(1);
    expect(String((sidePosts[0][1] as RequestInit).body)).toContain("first follow-up");
  });

  it.each(
    ["compaction_completed", "compaction_failed", "pi_compact_unavailable"].flatMap((terminal) =>
      [false, true].map((background) => [terminal, background] as const),
    ),
  )(
    "settles old Pi %s (background: %s) without ending a real turn",
    async (terminal, background) => {
      const id = "conv_legacy_pi";
      seedSession(id, []);
      await useChatStore.getState().switchTo(id);
      useChatStore.setState({ sessionHarness: "pi-native" });
      await useChatStore.getState().send("/compact", "agent_xyz");
      useChatStore.getState().enqueueMessage("after compact");
      const entry = conversationRegistry.peek(id)!;
      if (background) {
        seedSession("conv_other", []);
        await useChatStore.getState().switchTo("conv_other");
        seedConversationsCache([conv(id, "idle"), conv("conv_other", "idle")]);
      }
      const event =
        terminal === "pi_compact_unavailable"
          ? {
              type: "error" as const,
              source: "execution",
              toolName: null,
              error: { code: terminal, message: "Unavailable" },
            }
          : terminal === "compaction_completed"
            ? { type: "compaction_completed" as const, totalTokens: null }
            : { type: "compaction_failed" as const };
      const latch = entry.getState().sendLatchedAt;
      // A real turn or pending prompt must not be settled by this fallback.
      for (const state of [
        { sessionStatus: "running" as const, activeResponse: null },
        {
          sessionStatus: "idle" as const,
          activeResponse: { responseId: "real", state: "streaming" as const, error: null },
        },
        {
          sessionStatus: "idle" as const,
          activeResponse: null,
          pendingUserMessages: [
            { tempId: "pending_real", content: [{ type: "input_text" as const, text: "normal" }] },
          ],
        },
      ]) {
        entry.setState(state);
        handleSessionEvent(event, id);
        expect(entry.getState().status).toBe("streaming");
        expect(entry.getState().sendLatchedAt).toBe(latch);
      }
      entry.setState({ sessionStatus: "idle", activeResponse: null, pendingUserMessages: [] });
      handleSessionEvent(event, id);
      expect(entry.getState().status).toBe("idle");
      expect(entry.getState().sendLatchedAt).toBeNull();
      if (!background) useChatStore.getState().maybeFlushQueuedHead();
      await tick();
      expect(useChatStore.getState().queuedMessages).toEqual([]);
      expect(fetchMock).toHaveBeenCalledWith(
        `/v1/sessions/${id}/events`,
        expect.objectContaining({ body: expect.stringContaining("after compact") }),
      );
    },
  );

  it("keeps a failed compact queued for retry", async () => {
    seedSession("conv_compact", []);
    await useChatStore.getState().switchTo("conv_compact");
    useChatStore.setState({
      sessionHarness: "codex-native",
      status: "streaming",
      sessionStatus: "running",
    });
    useChatStore.getState().enqueueMessage("/compact");
    fetchMock.mockImplementation(async (url, init) => {
      if (String(url).endsWith("/events")) throw new Error("Host disconnected");
      return defaultFetchHandler(url as RequestInfo, init as RequestInit);
    });
    handleSessionEvent({ type: "session_status", conversationId: "conv_compact", status: "idle" });
    useChatStore.getState().maybeFlushQueuedHead();
    await tick();
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ command: "compact", text: "/compact", requiresRetry: true }),
    ]);
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    expect(useChatStore.getState().status).toBe("idle");
    fetchMock.mockImplementation(defaultFetchHandler);
    useChatStore.getState().steerMessage(useChatStore.getState().queuedMessages[0]!.queueId);
    await tick();
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/conv_compact/events",
      expect.objectContaining({
        body: JSON.stringify({ type: "compact", data: {} }),
      }),
    );
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it.each([false, true])("bulk steers SDK compact while busy (has prefix: %s)", async (prefix) => {
    const id = "conv_sdk_compact";
    seedSession(id, []);
    await useChatStore.getState().switchTo(id);
    useChatStore.setState({
      sessionHarness: "claude-sdk",
      status: "streaming",
      sessionStatus: "running",
    });
    const toastError = vi.spyOn(toast, "error");
    onTestFinished(() => toastError.mockRestore());
    if (prefix) useChatStore.getState().enqueueMessage("before compact");
    useChatStore.getState().enqueueMessage("/compact");
    useChatStore.getState().enqueueMessage("after compact");
    useChatStore.getState().steerAllQueuedMessages(id);
    await tick();
    const posts = fetchMock.mock.calls
      .filter(([url, init]) => url === `/v1/sessions/${id}/events` && init?.method === "POST")
      .map(([, init]) => JSON.parse(init!.body as string));
    expect(posts.map((p) => p.type)).toEqual(
      prefix ? ["message", "compact", "message"] : ["compact", "message"],
    );
    expect(posts.at(-1).data.content).toEqual([{ type: "input_text", text: "after compact" }]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("bulk steer stops at the first compact, retaining it and later messages", () => {
    const send = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_compact",
      boundAgentId: "agent_xyz",
      sessionHarness: "codex-native",
      status: "streaming",
      sessionStatus: "running",
      send,
    });
    for (const text of ["first", "second", "/compact", "after compact"])
      useChatStore.getState().enqueueMessage(text);
    useChatStore.setState((s) => ({
      boundAgentId: null,
      queuedMessages: s.queuedMessages.map((m) =>
        m.text === "after compact" ? { ...m, agentId: undefined } : m,
      ),
    }));
    useChatStore.getState().steerAllQueuedMessages("conv_compact");
    expect(send.mock.calls.map(([text]) => text)).toEqual(["first", "second"]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "/compact",
      "after compact",
    ]);
  });

  it("enqueueMessage holds the message client-side without POSTing while busy", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    // Busy: the enqueue-time flush must NOT fire, so both messages stay queued.
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "streaming",
      sessionStatus: "running",
      send: sendSpy,
    });
    useChatStore.getState().enqueueMessage("first", undefined);
    useChatStore.getState().enqueueMessage("second", undefined);

    const state = useChatStore.getState();
    expect(state.queuedMessages.map((m) => m.text)).toEqual(["first", "second"]);
    expect(state.queuedMessages.every((m) => m.conversationId === "conv_abc")).toBe(true);
    // Nothing is sent to the server while the agent is busy.
    expect(sendSpy).not.toHaveBeenCalled();
  });

  it("posts startup follow-ups in order while the native model is still loading", async () => {
    useChatStore.setState({
      conversationId: "conv_startup",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "streaming",
      sessionStatus: "running",
      startupPending: true,
      isNativeTerminalSession: true,
      sessionHarness: "codex-native",
      sessionModelSeeded: true,
      llmModel: null,
    });
    useChatStore.getState().enqueueMessage("second startup input");
    useChatStore.getState().enqueueMessage("third startup input");
    await tick();
    await tick();
    const posts = fetchMock.mock.calls
      .filter(([url, init]) => String(url).endsWith("/events") && init?.method === "POST")
      .map(([, init]) => JSON.parse(init!.body as string));
    expect(posts.map((post) => post.data.content[0].text)).toEqual([
      "second startup input",
      "third startup input",
    ]);
    expect(posts[0].data.stable_id).not.toBe(posts[1].data.stable_id);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
    expect(useChatStore.getState().pendingUserMessages.every((p) => !p.initialDraft)).toBe(true);

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: "delivered_first",
      itemType: "message",
      data: { role: "user", content: [{ type: "input_text", text: "second startup input" }] },
    });
    useChatStore.getState().enqueueMessage("ordinary busy follow-up");
    expect(useChatStore.getState().startupPending).toBe(false);
    expect(useChatStore.getState().queuedMessages.map((message) => message.text)).toEqual([
      "ordinary busy follow-up",
    ]);
  });

  it("retains pointer attachments and quote provenance when sending during startup", () => {
    const send = vi.fn().mockResolvedValue(undefined);
    const screenshot = new File(["pixels"], "element.png", { type: "image/png" });
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "Quoted text" }],
      text: "Update this element",
    };
    useChatStore.setState({
      conversationId: "conv_startup",
      boundAgentId: "agent_xyz",
      startupPending: true,
      send,
    });
    useChatStore.getState().enqueueMessage("Update this element", [screenshot], replyDraft);
    expect(send).toHaveBeenCalledWith("Update this element", "agent_xyz", [screenshot], {
      pinnedConversationId: "conv_startup",
      replyDraft,
    });
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("enqueueMessage is a no-op with no bound conversation", () => {
    useChatStore.setState({ conversationId: null });
    useChatStore.getState().enqueueMessage("orphan", undefined);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it.each(["steer", "idle", "bulk"])("carries quote provenance from enqueue through %s", (mode) => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "Actual card" }],
      text: "Answer",
    };
    const text = serializeReplyDraft(replyDraft);
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "streaming",
      sessionStatus: "running",
      send: sendSpy,
    });
    useChatStore.getState().enqueueMessage(text, undefined, replyDraft);
    const queued = useChatStore.getState().queuedMessages[0]!;
    expect(queued).toMatchObject({ text, replyDraft });
    expect(sendSpy).not.toHaveBeenCalled();
    if (mode === "steer") useChatStore.getState().steerMessage(queued.queueId);
    else if (mode === "bulk") useChatStore.getState().steerAllQueuedMessages("conv_abc");
    else {
      useChatStore.setState({ status: "idle", sessionStatus: "idle" });
      useChatStore.getState().maybeFlushQueuedHead();
    }
    expect(sendSpy).toHaveBeenCalledWith(
      text,
      "agent_xyz",
      undefined,
      expect.objectContaining({ replyDraft, stableId: queued.stableId }),
    );
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
  });

  it("dequeueMessage removes the message with the given id, keeping order", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      queuedMessages: [
        { queueId: "q_1", text: "first", conversationId: "conv_abc" },
        { queueId: "q_2", text: "second", conversationId: "conv_abc" },
        { queueId: "q_3", text: "third", conversationId: "conv_abc" },
      ],
    });
    useChatStore.getState().dequeueMessage("q_2");
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["first", "third"]);
    // Removing a missing id is a no-op.
    useChatStore.getState().dequeueMessage("q_missing");
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["first", "third"]);
  });

  it("reorderQueuedMessage moves a message before another within its conversation", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      queuedMessages: [
        { queueId: "q_1", text: "first", conversationId: "conv_abc" },
        { queueId: "q_2", text: "second", conversationId: "conv_abc" },
        { queueId: "q_3", text: "third", conversationId: "conv_abc" },
      ],
    });

    // Move the last message ahead of the first.
    useChatStore.getState().reorderQueuedMessage("q_3", "q_1");
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "third",
      "first",
      "second",
    ]);

    // beforeQueueId=null moves it to the end.
    useChatStore.getState().reorderQueuedMessage("third", "q_missing"); // (no such row)
    useChatStore.getState().reorderQueuedMessage("q_3", null);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "first",
      "second",
      "third",
    ]);
  });

  it("reorderQueuedMessage no-ops for a missing id or a self move", () => {
    const initial = [
      { queueId: "q_1", text: "first", conversationId: "conv_abc" },
      { queueId: "q_2", text: "second", conversationId: "conv_abc" },
    ];
    useChatStore.setState({ conversationId: "conv_abc", queuedMessages: initial });

    useChatStore.getState().reorderQueuedMessage("q_missing", "q_1");
    useChatStore.getState().reorderQueuedMessage("q_1", "q_1"); // before itself
    // Reference identity preserved — no state churn on a no-op.
    expect(useChatStore.getState().queuedMessages).toBe(initial);
  });

  it("reorderQueuedMessage only touches its own conversation's slots (interleaved queue)", () => {
    // The flat queue interleaves conversations; reordering conv_abc must leave
    // conv_other's entries at their absolute positions.
    useChatStore.setState({
      conversationId: "conv_abc",
      queuedMessages: [
        { queueId: "a1", text: "a-first", conversationId: "conv_abc" },
        { queueId: "o1", text: "other-1", conversationId: "conv_other" },
        { queueId: "a2", text: "a-second", conversationId: "conv_abc" },
        { queueId: "o2", text: "other-2", conversationId: "conv_other" },
        { queueId: "a3", text: "a-third", conversationId: "conv_abc" },
      ],
    });

    // Move a-third to the front of conv_abc's run.
    useChatStore.getState().reorderQueuedMessage("a3", "a1");

    // conv_abc reordered (a3, a1, a2); conv_other's o1/o2 keep their slots
    // (indices 1 and 3), so the flat array interleaves as below.
    expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual([
      "a3",
      "o1",
      "a1",
      "o2",
      "a2",
    ]);
  });

  it("reorderQueuedMessage won't move a message across conversations", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      queuedMessages: [
        { queueId: "a1", text: "a-first", conversationId: "conv_abc" },
        { queueId: "o1", text: "other-1", conversationId: "conv_other" },
      ],
    });

    // Target belongs to a different conversation → no-op.
    useChatStore.getState().reorderQueuedMessage("a1", "o1");
    expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual(["a1", "o1"]);
  });

  it("steerMessage sends the chosen message now and removes it from the queue", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      send: sendSpy,
      queuedMessages: [
        { queueId: "q_1", text: "first", conversationId: "conv_abc" },
        // A message queued while bound to a different agent still steers to
        // the agent it was composed for.
        { queueId: "q_2", text: "second", conversationId: "conv_abc", agentId: "agent_two" },
      ],
    });

    // Steer the second (non-head) message: it sends immediately, out of FIFO
    // order, to the agent captured at enqueue time.
    useChatStore.getState().steerMessage("q_2");
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["second", "agent_two"]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["first"]);

    // Steering a missing id is a no-op.
    useChatStore.getState().steerMessage("q_missing");
    expect(sendSpy).toHaveBeenCalledTimes(1);
  });

  it("steerMessage works on a native-terminal session (harness-agnostic)", () => {
    // Steer is offered for native sessions too: the runner delivers the POSTed
    // message via buffer→drain and the native app folds it in. steerMessage
    // itself doesn't branch on the harness — it just sends now.
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      isNativeTerminalSession: true,
      send: sendSpy,
      queuedMessages: [{ queueId: "q_1", text: "steer me", conversationId: "conv_abc" }],
    });
    useChatStore.getState().steerMessage("q_1");
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["steer me", "agent_xyz"]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("steerAllQueuedMessages sends the conversation's whole queue in FIFO order", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      send: sendSpy,
      queuedMessages: [
        { queueId: "a1", text: "a-first", conversationId: "conv_abc" },
        { queueId: "o1", text: "other-1", conversationId: "conv_other" },
        { queueId: "a2", text: "a-second", conversationId: "conv_abc", agentId: "agent_two" },
      ],
    });

    useChatStore.getState().steerAllQueuedMessages("conv_abc");
    expect(sendSpy.mock.calls.map((c) => c.slice(0, 2))).toEqual([
      ["a-first", "agent_xyz"],
      ["a-second", "agent_two"],
    ]);
    // Other conversations' queues are untouched.
    expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual(["o1"]);

    // Nothing left for this conversation → no-op.
    useChatStore.getState().steerAllQueuedMessages("conv_abc");
    expect(sendSpy).toHaveBeenCalledTimes(2);
  });

  describe("interruptAndSendQueuedMessage", () => {
    function seedRunningTurnWithQueue(answerInterrupt: () => Promise<Response>) {
      const sendSpy = vi.fn().mockResolvedValue(undefined);
      const interrupts: unknown[] = [];
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === "/v1/sessions/conv_abc/events" && init?.method === "POST") {
          interrupts.push(JSON.parse(String(init.body)));
          return answerInterrupt();
        }
        return defaultFetchHandler(input, init);
      });
      useChatStore.setState({
        conversationId: "conv_abc",
        boundAgentId: "agent_xyz",
        status: "idle",
        sessionStatus: "running",
        send: sendSpy,
        queuedMessages: [
          { queueId: "q_1", text: "keep researching", conversationId: "conv_abc" },
          { queueId: "o_1", text: "other chat", conversationId: "conv_other" },
          { queueId: "q_2", text: "no, don't do that", conversationId: "conv_abc" },
        ],
      });
      return { sendSpy, interrupts };
    }

    it("stops the running turn, then sends the chosen message ahead of the queue", async () => {
      let answer: (response: Response) => void = () => {};
      const { sendSpy, interrupts } = seedRunningTurnWithQueue(
        () =>
          new Promise<Response>((resolve) => {
            answer = resolve;
          }),
      );

      useChatStore.getState().interruptAndSendQueuedMessage("q_2");
      // It heads its conversation's queue; nothing is sent until the turn stops.
      expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual([
        "q_2",
        "o_1",
        "q_1",
      ]);
      expect(useChatStore.getState().stopRequested).toBe(true);
      expect(interrupts).toEqual([{ type: "interrupt", data: {} }]);
      useChatStore.getState().maybeFlushQueuedHead();
      expect(sendSpy).not.toHaveBeenCalled();

      answer(mockResponse({ queued: false }));
      await vi.waitFor(() => expect(useChatStore.getState().sessionStatus).toBe("idle"));
      // The composer's idle flush (ChatPage's effect) sends the head first.
      useChatStore.getState().maybeFlushQueuedHead();
      expect(sendSpy).toHaveBeenCalledTimes(1);
      expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["no, don't do that", "agent_xyz"]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual(["o_1", "q_1"]);
    });

    it("leaves the message at the head of the queue when the stop is refused", async () => {
      const toastError = vi.spyOn(toast, "error").mockReturnValue("stop-refused");
      onTestFinished(() => toastError.mockRestore());
      const { sendSpy } = seedRunningTurnWithQueue(async () =>
        mockResponse({ error: { code: "conflict", message: "busy" } }, { ok: false, status: 409 }),
      );

      useChatStore.getState().interruptAndSendQueuedMessage("q_2");
      expect(useChatStore.getState().stopRequested).toBe(true);
      await vi.waitFor(() => expect(toastError).toHaveBeenCalledOnce());
      expect(useChatStore.getState().stopRequested).toBe(false);
      // The agent keeps working, so the message waits, first in line, for the turn to end.
      expect(useChatStore.getState().sessionStatus).toBe("running");
      expect(sendSpy).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages[0]!.queueId).toBe("q_2");
    });

    it("sends right away when no turn is running", () => {
      const { sendSpy, interrupts } = seedRunningTurnWithQueue(async () => mockResponse({}));
      useChatStore.setState({ sessionStatus: "waiting" });

      useChatStore.getState().interruptAndSendQueuedMessage("q_2");
      // Background work alone isn't a turn to stop; the message goes now.
      expect(interrupts).toEqual([]);
      expect(useChatStore.getState().stopRequested).toBe(false);
      expect(sendSpy.mock.calls.map((c) => c[0])).toEqual(["no, don't do that"]);
    });

    const held = (patch: Partial<QueuedMessage>) => (s: ChatState) => ({
      queuedMessages: s.queuedMessages.map((m) => (m.queueId === "q_1" ? { ...m, ...patch } : m)),
    });
    it.each<[string, (s: ChatState) => Partial<ChatState>]>([
      ["a queued message waits for its host", held({ waitingForHost: true })],
      [
        "a queued message waits out a rate limit",
        held({ rateLimit: { retries: 1, order: 0, resendAt: Date.now() + 60_000 } }),
      ],
      [
        "an earlier message a rate limit refused waits for its Retry",
        held({ requiresRetry: true, rateLimit: { retries: 0, order: 0, resendAt: null } }),
      ],
      [
        "the first message is still held for startup",
        () => ({
          status: "streaming",
          pendingUserMessages: [
            {
              tempId: "pend_held",
              content: [{ type: "input_text", text: "held" }],
              initialDraft: { text: "held", files: [] },
              createdAtS: 0,
            },
          ],
        }),
      ],
      ["a stop is already on its way", () => ({ stopRequested: true })],
      [
        "the message itself needs its Retry",
        (s) => ({
          queuedMessages: s.queuedMessages.map((m) =>
            m.queueId === "q_2" ? { ...m, requiresRetry: true } : m,
          ),
        }),
      ],
    ])("leaves the turn running and the queue as it was when %s", (_case, hold) => {
      const { sendSpy, interrupts } = seedRunningTurnWithQueue(async () => mockResponse({}));
      useChatStore.setState(hold);
      const before = useChatStore.getState().queuedMessages;

      useChatStore.getState().interruptAndSendQueuedMessage("q_2");
      // Stopping now would send nothing: the held queue couldn't drain.
      expect(interrupts).toEqual([]);
      expect(sendSpy).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toEqual(before);
    });

    it("gets no queue id for a message the idle flush already sent", () => {
      const { sendSpy } = seedRunningTurnWithQueue(async () => mockResponse({}));
      useChatStore.setState({ sessionStatus: "idle", queuedMessages: [] });
      expect(useChatStore.getState().enqueueMessage("right away")).toBeNull();
      expect(sendSpy.mock.calls.map((c) => c[0])).toEqual(["right away"]);
      useChatStore.setState({ sessionStatus: "running" });
      expect(useChatStore.getState().enqueueMessage("later")).toEqual(expect.any(String));
    });

    it("ignores a message queued for another conversation", () => {
      const { sendSpy, interrupts } = seedRunningTurnWithQueue(async () => mockResponse({}));
      const before = useChatStore.getState().queuedMessages;
      useChatStore.getState().interruptAndSendQueuedMessage("o_1");
      expect(interrupts).toEqual([]);
      expect(sendSpy).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toEqual(before);
      expect(useChatStore.getState().sessionStatus).toBe("running");
    });
  });

  it("steerAllQueuedMessages leaves the queue intact without an agent", () => {
    const sendSpy = vi.fn();
    const queuedMessages = [{ queueId: "q_1", text: "keep me", conversationId: "conv_abc" }];
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: null,
      status: "streaming",
      sessionStatus: "running",
      send: sendSpy,
      queuedMessages,
    });
    useChatStore.getState().steerAllQueuedMessages("conv_abc");
    expect(useChatStore.getState().queuedMessages).toEqual(queuedMessages);
    expect(sendSpy).not.toHaveBeenCalled();
  });

  describe("queued send failure recovery", () => {
    beforeEach(() => {
      useChatStore.setState({
        conversationId: "conv_abc",
        boundAgentId: "agent_xyz",
        abortController: new AbortController(),
        status: "streaming",
        sessionStatus: "running",
        failedSendDraft: null,
      });
    });

    it("retains the failed batch before newer drafts and retries with its original files, quotes, and IDs", async () => {
      const replyDraft: StoredReplyDraft = {
        version: 1,
        quotes: [{ before: "", text: "Quoted answer" }],
        text: "Follow-up question",
      };
      const text = serializeReplyDraft(replyDraft);
      const file = new File(["png!"], "shot.png", { type: "image/png" });
      const posted: { text: string; stableId: string }[] = [];
      let failPosts = true;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/resources/files")) {
          return mockResponse({
            id: "file_queue",
            name: file.name,
            metadata: { filename: file.name, bytes: 4, created_at: 0 },
          });
        }
        if (String(input).endsWith("/events") && init?.method === "POST") {
          const { data } = JSON.parse(init.body as string);
          posted.push({
            text: data.content.find((block: { type: string }) => block.type === "input_text").text,
            stableId: data.stable_id,
          });
          if (failPosts) {
            return mockResponse({ detail: "temporarily unavailable" }, { ok: false, status: 503 });
          }
        }
        return defaultFetchHandler(input, init);
      });
      useChatStore.getState().enqueueMessage(text, [file], replyDraft);
      useChatStore.getState().enqueueMessage("second queued message");
      const original = useChatStore.getState().queuedMessages;
      useChatStore.getState().steerAllQueuedMessages("conv_abc");
      useChatStore.getState().enqueueMessage("newer draft");

      await vi.waitFor(() => {
        expect(
          useChatStore.getState().blocks.filter((block) => block.type === "error"),
        ).toHaveLength(2);
      });
      expect(useChatStore.getState().queuedMessages).toEqual([
        ...original.map((message) => ({ ...message, requiresRetry: true })),
        expect.objectContaining({ text: "newer draft" }),
      ]);
      expect(useChatStore.getState().queuedMessages[0]!.files![0]).toBe(file);
      expect(useChatStore.getState().failedSendDraft).toBeNull();
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);

      useChatStore.setState({ status: "idle", sessionStatus: "idle" });
      useChatStore.getState().maybeFlushQueuedHead();
      expect(posted).toHaveLength(2);
      expect(useChatStore.getState().queuedMessages).toHaveLength(3);

      failPosts = false;
      useChatStore.getState().steerAllQueuedMessages("conv_abc");
      await vi.waitFor(() => expect(posted).toHaveLength(5));
      expect(posted.map((message) => message.text)).toEqual([
        text,
        "second queued message",
        text,
        "second queued message",
        "newer draft",
      ]);
      expect(posted[2]!.stableId).toBe(original[0]!.stableId);
      expect(posted[3]!.stableId).toBe(original[1]!.stableId);
      expect(useChatStore.getState().queuedMessages).toEqual([]);
      expect(
        fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/resources/files")),
      ).toHaveLength(1);
    });

    it.each(["post", "upload"])(
      "retains only the failed message after a partial %s failure",
      async (phase) => {
        const file = new File(["png!"], "shot.png", { type: "image/png" });
        const posted: string[] = [];
        fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).endsWith("/resources/files")) {
            return phase === "upload"
              ? mockResponse({ detail: "upload unavailable" }, { ok: false, status: 503 })
              : mockResponse({
                  id: "file_queue",
                  name: file.name,
                  metadata: { filename: file.name },
                });
          }
          if (String(input).endsWith("/events") && init?.method === "POST") {
            const { data } = JSON.parse(init.body as string);
            const text = data.content.find(
              (block: { type: string }) => block.type === "input_text",
            ).text;
            posted.push(text);
            if (text === "second") {
              return mockResponse(
                { detail: "temporarily unavailable" },
                { ok: false, status: 503 },
              );
            }
          }
          return defaultFetchHandler(input, init);
        });
        useChatStore.getState().enqueueMessage("first");
        useChatStore.getState().enqueueMessage("second", [file]);
        useChatStore.getState().enqueueMessage("third");
        const failed = useChatStore.getState().queuedMessages[1]!;
        useChatStore.getState().steerAllQueuedMessages("conv_abc");
        await vi.waitFor(() => expect(posted).toContain("third"));
        expect(useChatStore.getState().queuedMessages).toEqual([
          { ...failed, requiresRetry: true },
        ]);
        expect(useChatStore.getState().failedSendDraft).toBeNull();
      },
    );

    it("keeps a background send that waited its turn behind a rate-limited message", async () => {
      seedSession("conv_other", []);
      const posted: string[] = [];
      let refuseFirst: (() => void) | undefined;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/sessions/conv_abc/events") && init?.method === "POST") {
          const text = (JSON.parse(String(init.body)) as { data: { content: { text: string }[] } })
            .data.content[0]!.text;
          posted.push(text);
          if (text === "first") {
            return new Promise<Response>((resolve) => {
              refuseFirst = () =>
                resolve(
                  new Response(
                    JSON.stringify({ error: { code: "rate_limited", message: "Slow down" } }),
                    {
                      status: 429,
                      headers: { "Content-Type": "application/json", "Retry-After": "1" },
                    },
                  ),
                );
            });
          }
          return mockResponse({ queued: true, item_id: "item_next" });
        }
        return defaultFetchHandler(input, init);
      });
      useChatStore.getState().enqueueMessage("first");
      useChatStore.getState().enqueueMessage("second");
      useChatStore.getState().steerMessage(useChatStore.getState().queuedMessages[0]!.queueId);
      await vi.waitFor(() => expect(refuseFirst).toBeDefined());
      await useChatStore.getState().switchTo("conv_other");

      // The sidebar reads the left session idle, so its background flush takes "second",
      // which waits its turn behind "first".
      seedConversationsCache([conv("conv_abc", "idle"), conv("conv_other", "idle")]);
      useChatStore.getState().flushBackgroundQueues();
      await tick();
      refuseFirst!();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
          "first",
          "second",
        ]),
      );
      expect(posted).toEqual(["first"]);
      expect(useChatStore.getState().queuedMessages[0]?.rateLimit?.resendAt).toEqual(
        expect.any(Number),
      );
    });

    it("drops a waiting stop once a background flush starts the session's next turn", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      seedSession("conv_other", []);
      let interrupts = 0;
      const posted: string[] = [];
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/sessions/conv_abc/events") && init?.method === "POST") {
          const body = String(init.body);
          if (body.includes('"interrupt"')) {
            interrupts += 1;
            return Promise.resolve(
              new Response(
                JSON.stringify({ error: { code: "rate_limited", message: "Slow down" } }),
                {
                  status: 429,
                  headers: { "Content-Type": "application/json", "Retry-After": "1" },
                },
              ),
            );
          }
          posted.push(
            (JSON.parse(body) as { data: { content: { text: string }[] } }).data.content[0]!.text,
          );
          return Promise.resolve(mockResponse({ queued: true, item_id: "item_next" }));
        }
        return defaultFetchHandler(input, init);
      });
      useChatStore.getState().enqueueMessage("next");
      useChatStore.getState().stop();
      await vi.waitFor(() => expect(interrupts).toBe(1));
      await useChatStore.getState().switchTo("conv_other");

      // Its own stream is away: only the sidebar sees the turn end, and the flush starts the next.
      seedConversationsCache([conv("conv_abc", "idle"), conv("conv_other", "idle")]);
      useChatStore.getState().flushBackgroundQueues();
      await vi.waitFor(() => expect(posted).toEqual(["next"]));
      await vi.advanceTimersByTimeAsync(10_000);

      expect(interrupts).toBe(1);
    });

    it("keeps failed messages with their conversation and pauses background flushing after a switch", async () => {
      seedSession("conv_other", []);
      let failPost: (() => void) | undefined;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/v1/sessions/conv_abc/events") && init?.method === "POST") {
          if (!failPost) {
            return new Promise<Response>((resolve) => {
              failPost = () => resolve(mockResponse({}, { ok: false, status: 503 }));
            });
          }
          return mockResponse({}, { ok: false, status: 503 });
        }
        return defaultFetchHandler(input, init);
      });
      useChatStore.getState().enqueueMessage("first");
      useChatStore.getState().enqueueMessage("second");
      const original = useChatStore.getState().queuedMessages;
      useChatStore.getState().steerAllQueuedMessages("conv_abc");
      await vi.waitFor(() => expect(failPost).toBeDefined());
      await useChatStore.getState().switchTo("conv_other");
      failPost!();
      await vi.waitFor(() => expect(useChatStore.getState().queuedMessages).toHaveLength(2));
      expect(useChatStore.getState().queuedMessages).toEqual(
        original.map((message) => ({ ...message, requiresRetry: true })),
      );
      expect(useChatStore.getState().conversationId).toBe("conv_other");
      expect(useChatStore.getState().blocks.filter((block) => block.type === "error")).toEqual([]);
      expect(useChatStore.getState().failedSendDraft).toBeNull();

      seedConversationsCache([conv("conv_abc", "idle"), conv("conv_other", "idle")]);
      const callsBeforeFlush = fetchMock.mock.calls.length;
      useChatStore.getState().flushBackgroundQueues();
      await tick();
      expect(fetchMock.mock.calls).toHaveLength(callsBeforeFlush);
      expect(useChatStore.getState().queuedMessages).toHaveLength(2);
    });
  });

  it("maybeFlushQueuedHead flushes the head FIFO, one per idle", async () => {
    // Spy on send so the flush's contract (which head, in what order) is
    // asserted without depending on the full bind→/events network path.
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "idle",
      send: sendSpy,
      queuedMessages: [
        { queueId: "q_1", text: "first", conversationId: "conv_abc" },
        { queueId: "q_2", text: "second", conversationId: "conv_abc" },
      ],
    });

    // Idle + head present → head ("first") is removed and sent; tail remains.
    useChatStore.getState().maybeFlushQueuedHead();
    await tick();
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["second"]);
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["first", "agent_xyz"]);

    // Next idle → the next message flushes; queue empties.
    useChatStore.getState().maybeFlushQueuedHead();
    await tick();
    expect(useChatStore.getState().queuedMessages).toEqual([]);
    expect(sendSpy).toHaveBeenCalledTimes(2);
    expect(sendSpy.mock.calls[1]!.slice(0, 2)).toEqual(["second", "agent_xyz"]);
  });

  // Regression: a background shell / still-running sub-agent keeps the session
  // in `waiting` after the turn ends, but the server's turn gate is already
  // free. The flush must NOT treat `waiting` as busy — otherwise a queued
  // message stays stuck until full idle even though a new turn could start now.
  it("flushes the head on `waiting` (background work outlives the turn)", async () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "waiting",
      backgroundTaskCount: 1,
      send: sendSpy,
      queuedMessages: [{ queueId: "q_1", text: "first", conversationId: "conv_abc" }],
    });

    useChatStore.getState().maybeFlushQueuedHead();
    await tick();
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["first", "agent_xyz"]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("does not flush a queue owned by a different conversation", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "idle",
      send: sendSpy,
      queuedMessages: [{ queueId: "q_1", text: "elsewhere", conversationId: "conv_other" }],
    });
    useChatStore.getState().maybeFlushQueuedHead();
    // The only queued message belongs to conv_other, so nothing flushes here.
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["elsewhere"]);
    expect(sendSpy).not.toHaveBeenCalled();
  });

  // Regression: the queue is one flat array across conversations. An undrained
  // message from another conversation must NOT block the bound conversation's
  // messages — flush the first message OF THE BOUND CONVERSATION, not the global
  // array head. A head-only guard stranded the local messages forever.
  it("flushes past a foreign head to reach the bound conversation's message", async () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "idle",
      send: sendSpy,
      queuedMessages: [
        // Foreign message sits at index 0 (queued in conv_other, never drained).
        { queueId: "q_1", text: "foreign", conversationId: "conv_other" },
        { queueId: "q_2", text: "mine-1", conversationId: "conv_abc" },
        { queueId: "q_3", text: "mine-2", conversationId: "conv_abc" },
      ],
    });

    useChatStore.getState().maybeFlushQueuedHead();
    await tick();
    // The bound conversation's FIRST message flushes; the foreign head is left
    // untouched, and the bound conversation's FIFO order is preserved.
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["mine-1", "agent_xyz"]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "foreign",
      "mine-2",
    ]);
  });

  // Regression: a message flushes to the agent it was COMPOSED for, even if the
  // binding changed (e.g. a /model switch) between enqueue and drain.
  it("flushes to the agent captured at enqueue time, not the current binding", async () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    // Bound to agent_one when queuing.
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_one",
      status: "streaming",
      sessionStatus: "running",
      send: sendSpy,
    });
    useChatStore.getState().enqueueMessage("composed for one", undefined);
    expect(useChatStore.getState().queuedMessages[0]!.agentId).toBe("agent_one");

    // Binding changes to agent_two, then the session idles and flushes.
    useChatStore.setState({ boundAgentId: "agent_two", status: "idle", sessionStatus: "idle" });
    useChatStore.getState().maybeFlushQueuedHead();
    await tick();
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["composed for one", "agent_one"]);
  });

  it("clearQueuedMessages drops only the given conversation's messages", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      queuedMessages: [
        { queueId: "q_1", text: "a1", conversationId: "conv_abc" },
        { queueId: "q_2", text: "b1", conversationId: "conv_other" },
        { queueId: "q_3", text: "a2", conversationId: "conv_abc" },
      ],
    });
    useChatStore.getState().clearQueuedMessages("conv_abc");
    // Only conv_other's message survives.
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["b1"]);
  });

  it("does not flush while busy (streaming or running)", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    const base = {
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      send: sendSpy,
      queuedMessages: [{ queueId: "q_1", text: "wait", conversationId: "conv_abc" }],
    };

    // Local send still in flight.
    useChatStore.setState({ ...base, status: "streaming", sessionStatus: "idle" });
    useChatStore.getState().maybeFlushQueuedHead();
    // Server-side turn still running.
    useChatStore.setState({ ...base, status: "idle", sessionStatus: "running" });
    useChatStore.getState().maybeFlushQueuedHead();

    expect(sendSpy).not.toHaveBeenCalled();
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["wait"]);
  });

  // Regression: a message queued while the agent was ALREADY idle (the send
  // routed to the queue on a stale busy read, but no future idle edge follows)
  // must still flush. Edge-triggering on the idle SSE event stranded it — the
  // bug this level-triggered design fixes.
  it("flushes a message queued while already idle (no future idle edge)", async () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "idle",
      send: sendSpy,
      queuedMessages: [],
    });

    // Enqueue while idle — enqueueMessage triggers a flush itself, so no
    // session_status event is needed to unstick it.
    useChatStore.getState().enqueueMessage("stranded?", undefined);
    await tick();

    expect(useChatStore.getState().queuedMessages).toEqual([]);
    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["stranded?", "agent_xyz"]);
  });

  /**
   * Drive a send whose POST never settles, leaving `status` latched to
   * "streaming", then queue a message behind it.
   *
   * @param rowStatus - the session's status in the sidebar cache, i.e. the
   *   server's own view of whether a turn is running.
   * @returns the texts delivered to /events, appended to as the test advances.
   */
  async function wedgeOnHungSend(rowStatus: Conversation["status"]): Promise<string[]> {
    seedConversationsCache([conv("conv_abc", rowStatus)]);
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
      queuedMessages: [],
    });

    const delivered: string[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_abc/events" && init?.method === "POST") {
        const text = JSON.parse(init.body as string).data.content[0].text;
        delivered.push(text);
        if (text === "hung") return new Promise<Response>(() => {});
        return mockResponse({ queued: true, item_id: "ci_ok" });
      }
      return defaultFetchHandler(input, init);
    });

    void useChatStore.getState().send("hung", "agent_xyz");
    await vi.advanceTimersByTimeAsync(1);
    expect(delivered).toEqual(["hung"]);
    expect(useChatStore.getState().status).toBe("streaming");

    // enqueueMessage flushes eagerly; the latch must hold it back.
    useChatStore.getState().enqueueMessage("queued", undefined);
    await vi.advanceTimersByTimeAsync(1);
    expect(delivered).toEqual(["hung"]);
    return delivered;
  }

  it("drains the queue once a stranded send latch outlives any plausible POST", async () => {
    // The wedge: postEvent has no timeout, so a POST whose connection dies
    // mid-flight never settles. `status` stays "streaming" forever and that
    // same flag gates the queue — every later message queues with no error and
    // no recovery short of a page reload.
    vi.useFakeTimers();
    try {
      const delivered = await wedgeOnHungSend("idle");

      // Still within the window a real POST could take: the latch is honored.
      await vi.advanceTimersByTimeAsync(120_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.advanceTimersByTimeAsync(1);
      expect(delivered).toEqual(["hung"]);

      // Past it, with the session's own row reading idle, the latch is
      // stranded: it clears and the queue drains.
      await vi.advanceTimersByTimeAsync(60_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.advanceTimersByTimeAsync(1);
      expect(delivered).toEqual(["hung", "queued"]);
      expect(useChatStore.getState().queuedMessages).toEqual([]);
      // The stale latch was cleared — the drain's own send owns this one, and
      // its clock restarts, so it can't inherit the stranded send's staleness.
      expect(useChatStore.getState().status).toBe("streaming");
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the queue parked when the session is genuinely running", async () => {
    // Same elapsed time, different server truth. Overriding the latch here
    // would double-send into a live turn, so only the server's own idle row
    // may override it.
    vi.useFakeTimers();
    try {
      const delivered = await wedgeOnHungSend("running");

      await vi.advanceTimersByTimeAsync(300_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.advanceTimersByTimeAsync(1);
      expect(delivered).toEqual(["hung"]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["queued"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("recovers each conversation's own stranded send independently", () => {
    // `status` and the latch are per-conversation now, so clearing ONE
    // conversation's stranded latch must not disarm another's. A single shared
    // timestamp let recovering A strand B — B stayed "streaming" but could no
    // longer age out, so its composer and queue wedged until reload.
    seedConversationsCache([conv("conv_a", "idle"), conv("conv_b", "idle")]);
    // A stale timestamp is stranded without advancing timers (well past the
    // 180s SEND_CHAIN_MAX_WAIT_MS window).
    const stale = Date.now() - 10 * 60_000;
    const wedged: Partial<ConversationState> = {
      status: "streaming",
      sessionStatus: "idle",
      boundAgentId: "agent_xyz",
      activeResponse: null,
      sendLatchedAt: stale,
    };
    // Two conversations, each holding its own hung-send latch.
    bindConversationForTest("conv_a", wedged);
    bindConversationForTest("conv_b", wedged);

    // Recover A (active): its stranded latch clears and its status settles.
    bindConversationForTest("conv_a");
    useChatStore.getState().maybeFlushQueuedHead();
    expect(useChatStore.getState().status).toBe("idle");
    expect(useChatStore.getState().sendLatchedAt).toBeNull();

    // B is untouched — its own latch survived A's recovery.
    const b = conversationRegistry.peek("conv_b")!.getState();
    expect(b.status).toBe("streaming");
    expect(b.sendLatchedAt).toBe(stale);

    // And B is still independently recoverable. Pre-fix, A's recovery nulled the
    // shared scalar, so B's latch read as absent and it could never age out.
    bindConversationForTest("conv_b");
    useChatStore.getState().maybeFlushQueuedHead();
    expect(useChatStore.getState().status).toBe("idle");
  });
});

describe("chatStore — background cross-session flush", () => {
  /** /events POSTs the flush fired, as (conversationId, text) pairs. */
  const eventPosts = (): { id: string; text: string }[] =>
    fetchMock.mock.calls
      .filter(
        ([u, init]) =>
          typeof u === "string" &&
          /\/v1\/sessions\/([^/]+)\/events$/.test(u) &&
          (init as RequestInit | undefined)?.method === "POST",
      )
      .map(([u, init]) => {
        const id = /\/v1\/sessions\/([^/]+)\/events$/.exec(u as string)![1]!;
        const body = JSON.parse((init as RequestInit).body as string);
        const text = (body.data?.content ?? []).find(
          (b: { type: string }) => b.type === "input_text",
        )?.text;
        return { id, text };
      });

  it("flushes an idle non-active conversation's head via postEvent", async () => {
    // Viewing conv_active; conv_bg is idle in the sidebar cache with a queue.
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_1", text: "bg-first", conversationId: "conv_bg" },
        { queueId: "q_2", text: "bg-second", conversationId: "conv_bg" },
      ],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();

    // One POST to conv_bg (FIFO head only); its head left the queue, tail stays.
    expect(eventPosts()).toEqual([{ id: "conv_bg", text: "bg-first" }]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["bg-second"]);
  });

  /** A sidebar row whose host reads `hostOnline` (`undefined` leaves it unknown). */
  const hostRow = (id: string, hostOnline: boolean | null | undefined): Conversation => ({
    ...conv(id, "idle"),
    ...(hostOnline === undefined ? {} : { host_online: hostOnline }),
  });
  /** The background /events POSTs: their stable id and hold header. */
  const backgroundPosts = (): { stableId: string; hold: string | null }[] =>
    fetchMock.mock.calls
      .filter(
        ([u, init]) =>
          typeof u === "string" &&
          /\/v1\/sessions\/conv_bg\/events$/.test(u) &&
          (init as RequestInit | undefined)?.method === "POST",
      )
      .map(([, init]) => ({
        stableId: JSON.parse((init as RequestInit).body as string).data.stable_id,
        hold: new Headers((init as RequestInit).headers).get("x-omnigent-hold-when-host-offline"),
      }));

  it.each(["host", "sandbox"])(
    "releases background %s holds in order only once the host is known to be back",
    async (hold) => {
      const sandbox = hold === "sandbox" ? { sandboxStartDeadline: Date.now() + 60_000 } : {};
      useChatStore.setState({
        conversationId: "conv_active",
        queuedMessages: [
          { queueId: "q_1", text: "before", stableId: "s1", conversationId: "conv_bg" },
          {
            queueId: "q_2",
            text: "held",
            stableId: "s2",
            conversationId: "conv_bg",
            waitingForHost: true,
            ...sandbox,
          },
          {
            queueId: "q_3",
            text: "also held",
            stableId: "s3",
            conversationId: "conv_bg",
            waitingForHost: true,
            ...sandbox,
          },
          { queueId: "q_4", text: "after", stableId: "s4", conversationId: "conv_bg" },
        ],
      });
      for (const hostOnline of [false, undefined, null]) {
        seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", hostOnline)]);
        useChatStore.getState().flushBackgroundQueues();
        // eslint-disable-next-line no-await-in-loop -- check each liveness observation before the next.
        await tick();
        expect(backgroundPosts()).toEqual([]);
        expect(useChatStore.getState().queuedMessages.map((m) => m.stableId)).toEqual([
          "s1",
          "s2",
          "s3",
          "s4",
        ]);
      }

      seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
      for (let i = 0; i < 5; i += 1) {
        useChatStore.getState().flushBackgroundQueues();
        useChatStore.getState().flushBackgroundQueues();
        // eslint-disable-next-line no-await-in-loop -- each POST settles before the next flush.
        await tick();
      }

      expect(backgroundPosts()).toEqual([
        { stableId: "s1", hold: "on" },
        { stableId: "s2", hold: "on" },
        { stableId: "s3", hold: "on" },
        { stableId: "s4", hold: "on" },
      ]);
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    },
  );

  it("sends a held background message after the recheck when its host read online all along", async () => {
    const now = vi.spyOn(Date, "now");
    onTestFinished(() => now.mockRestore());
    const start = Date.now();
    now.mockReturnValue(start);
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "held",
          stableId: "s1",
          conversationId: "conv_bg",
          waitingForHost: true,
        },
      ],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();
    now.mockReturnValue(start + HOST_HOLD_RECHECK_MS - 1);
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(backgroundPosts()).toEqual([]);

    now.mockReturnValue(start + HOST_HOLD_RECHECK_MS);
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(backgroundPosts()).toEqual([{ stableId: "s1", hold: "on" }]);
  });

  it("holds a background send its still-offline host refuses again, under the same stable id", async () => {
    const now = vi.spyOn(Date, "now");
    onTestFinished(() => now.mockRestore());
    const start = Date.now();
    now.mockReturnValue(start);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
        return mockResponse(
          { error: { code: "host_offline", message: "The host for this session is offline." } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "one",
          stableId: "s1",
          conversationId: "conv_bg",
          waitingForHost: true,
        },
        { queueId: "q_2", text: "two", stableId: "s2", conversationId: "conv_bg" },
      ],
    });
    useChatStore.getState().flushBackgroundQueues();
    // The sidebar reads the host online, but its connection is still down.
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();

    expect(backgroundPosts()).toEqual([{ stableId: "s1", hold: "on" }]);
    expect(
      useChatStore.getState().queuedMessages.map((m) => [m.stableId, m.waitingForHost === true]),
    ).toEqual([
      ["s1", true],
      ["s2", false],
    ]);
    const notices = conversationRegistry
      .peek("conv_bg")!
      .getState()
      .blocks.filter((b) => b.type === "error");
    expect(notices).toMatchObject([
      {
        code: "host_offline",
        level: "info",
        title: "Waiting for host",
        message: "The host for this session is offline.",
      },
    ]);

    // Every later trigger before the recheck leaves it held: no requeue loop.
    for (let i = 0; i < 5; i += 1) {
      now.mockReturnValue(start + i * 10_000);
      useChatStore.getState().flushBackgroundQueues();
      // eslint-disable-next-line no-await-in-loop -- each trigger settles before the next.
      await tick();
    }
    expect(backgroundPosts()).toHaveLength(1);
  });

  it("sends a refused background send once its host is back, if seen offline during the POST", async () => {
    vi.useFakeTimers();
    let refuse: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
        if (refuse !== null) return defaultFetchHandler(input, init);
        return new Promise<Response>((resolve) => {
          refuse = () =>
            resolve(
              mockResponse(
                {
                  error: { code: "host_offline", message: "The host for this session is offline." },
                },
                { ok: false, status: 503 },
              ),
            );
        });
      }
      return defaultFetchHandler(input, init);
    });
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "one",
          stableId: "s1",
          conversationId: "conv_bg",
          waitingForHost: true,
        },
        { queueId: "q_2", text: "two", stableId: "s2", conversationId: "conv_bg" },
      ],
    });
    useChatStore.getState().flushBackgroundQueues();
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);
    expect(backgroundPosts()).toHaveLength(1);

    // The host drops while s1's POST is in flight, which then is refused.
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.getState().flushBackgroundQueues();
    refuse!();
    await vi.advanceTimersByTimeAsync(1);
    expect(useChatStore.getState().queuedMessages[0]?.waitingForHost).toBe(true);

    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);
    expect(backgroundPosts()).toEqual([
      { stableId: "s1", hold: "on" },
      { stableId: "s1", hold: "on" },
    ]);
  });

  it("retries a refused background send on its own after the recheck, with no other flush", async () => {
    vi.useFakeTimers();
    let refusals = 1;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (
        refusals > 0 &&
        /\/v1\/sessions\/conv_bg\/events$/.test(String(input)) &&
        init?.method === "POST"
      ) {
        refusals -= 1;
        return mockResponse(
          { error: { code: "host_offline", message: "The host for this session is offline." } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "one",
          stableId: "s1",
          conversationId: "conv_bg",
          waitingForHost: true,
        },
      ],
    });
    useChatStore.getState().flushBackgroundQueues();
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);
    expect(backgroundPosts()).toHaveLength(1);
    expect(useChatStore.getState().queuedMessages[0]?.waitingForHost).toBe(true);

    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS);
    expect(backgroundPosts()).toEqual([
      { stableId: "s1", hold: "on" },
      { stableId: "s1", hold: "on" },
    ]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);

    await vi.advanceTimersByTimeAsync(3 * HOST_HOLD_RECHECK_MS);
    expect(backgroundPosts()).toHaveLength(2);
  });

  it("does not carry a background hold's offline sighting across opening the session", async () => {
    const now = vi.spyOn(Date, "now");
    onTestFinished(() => now.mockRestore());
    now.mockReturnValue(Date.now());
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "held",
          stableId: "s1",
          conversationId: "conv_bg",
          waitingForHost: true,
        },
      ],
    });
    useChatStore.getState().flushBackgroundQueues();
    useChatStore.setState({ conversationId: "conv_bg" });
    useChatStore.setState({ conversationId: "conv_active" });

    // Read online since the user left: a recheck, not a release on the earlier sighting.
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(backgroundPosts()).toEqual([]);
  });

  /** A held background send for conv_bg. */
  const heldBg = (stableId: string) => ({
    queueId: `q_${stableId}`,
    text: stableId,
    stableId,
    conversationId: "conv_bg",
    waitingForHost: true,
  });

  it("does not carry an offline sighting to a later hold once the held send was removed", async () => {
    const now = vi.spyOn(Date, "now");
    onTestFinished(() => now.mockRestore());
    now.mockReturnValue(Date.now());
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({ conversationId: "conv_active", queuedMessages: [heldBg("s1")] });
    useChatStore.getState().flushBackgroundQueues();
    // The user deletes the held send while the session stays in the background.
    useChatStore.setState({ queuedMessages: [] });
    useChatStore.getState().flushBackgroundQueues();

    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.setState({ queuedMessages: [heldBg("s2")] });
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(backgroundPosts()).toEqual([]);
  });

  it("waits a fresh recheck after a refusal that landed while the session was open", async () => {
    vi.useFakeTimers();
    let refuse: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
        if (refuse !== null) return defaultFetchHandler(input, init);
        return new Promise<Response>((resolve) => {
          refuse = () =>
            resolve(
              mockResponse(
                {
                  error: { code: "host_offline", message: "The host for this session is offline." },
                },
                { ok: false, status: 503 },
              ),
            );
        });
      }
      return defaultFetchHandler(input, init);
    });
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({ conversationId: "conv_active", queuedMessages: [heldBg("s1")] });
    useChatStore.getState().flushBackgroundQueues();
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);
    expect(backgroundPosts()).toHaveLength(1);

    // The user opens the session; the refusal lands there, and its recheck passes while open.
    useChatStore.setState({ conversationId: "conv_bg" });
    refuse!();
    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS);
    useChatStore.setState({ conversationId: "conv_active" });

    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);
    expect(backgroundPosts()).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS);
    expect(backgroundPosts()).toHaveLength(2);
  });

  it("keeps a background recheck alive when the session's entry is evicted", async () => {
    vi.useFakeTimers();
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.setState({ conversationId: "conv_active", queuedMessages: [heldBg("s1")] });
    useChatStore.getState().flushBackgroundQueues();
    conversationRegistry.release("conv_bg");

    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS);
    expect(backgroundPosts()).toEqual([{ stableId: "s1", hold: "on" }]);
  });

  it("arms a background recheck when the user leaves a session with held sends", async () => {
    vi.useFakeTimers();
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.setState({ conversationId: "conv_bg", queuedMessages: [heldBg("s1")] });
    // Leaving is the only trigger: no queue or sidebar change follows.
    useChatStore.setState({ conversationId: "conv_active" });

    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS);
    expect(backgroundPosts()).toEqual([{ stableId: "s1", hold: "on" }]);
  });

  it("starts a fresh recheck for a hold that was drained as a side chat meanwhile", async () => {
    vi.useFakeTimers();
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", true)]);
    useChatStore.setState({ conversationId: "conv_active", queuedMessages: [heldBg("s1")] });
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS / 2);

    // The session opens as a side chat, which drains its queue off its own entry, then closes.
    useChatStore.getState().maybeFlushQueuedHead("conv_bg");
    useChatStore.getState().flushBackgroundQueues();
    conversationRegistry.release("conv_bg");
    useChatStore.getState().flushBackgroundQueues();

    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS / 2);
    expect(backgroundPosts()).toEqual([]);
    await vi.advanceTimersByTimeAsync(HOST_HOLD_RECHECK_MS / 2);
    expect(backgroundPosts()).toEqual([{ stableId: "s1", hold: "on" }]);
  });

  it("does not flush a non-active conversation whose first message is still held", async () => {
    // Its row reads idle while the first message waits locally for startup.
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    conversationRegistry.acquire("conv_bg").setState({
      pendingUserMessages: [
        {
          tempId: "pend_held",
          content: [{ type: "input_text", text: "held" }],
          initialDraft: { text: "held", files: [] },
          createdAtS: 0,
        },
      ],
    });
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_1", text: "behind", conversationId: "conv_bg" }],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();

    expect(eventPosts()).toEqual([]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["behind"]);
  });

  it("does not flush a non-active conversation that is not idle", async () => {
    seedConversationsCache([conv("conv_active", "idle"), conv("conv_bg", "running")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_1", text: "wait", conversationId: "conv_bg" }],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();

    expect(eventPosts()).toEqual([]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["wait"]);
  });

  it("skips the active conversation (owned by the foreground flush)", async () => {
    // conv_active is idle with a queue, but background flush must leave it to
    // maybeFlushQueuedHead — otherwise both paths would race the same message.
    seedConversationsCache([conv("conv_active", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_1", text: "mine", conversationId: "conv_active" }],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();

    expect(eventPosts()).toEqual([]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["mine"]);
  });

  it("leaves a message queued when its background POST fails", async () => {
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_1", text: "retry-me", conversationId: "conv_bg" }],
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        return mockResponse({}, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();

    // POST failed → the message is re-queued for the next trigger to retry.
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["retry-me"]);
  });

  it("does not re-POST a just-failed conversation within its cooldown", async () => {
    // Guards the retry-storm case: a persistently-failing idle conversation
    // must not be hammered when the queue-change effect re-fires immediately.
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_1", text: "flaky", conversationId: "conv_bg" }],
    });
    let posts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        posts += 1;
        return mockResponse({}, { ok: false, status: 503 });
      }
      return defaultFetchHandler(input, init);
    });

    // First flush POSTs once and fails → re-queued + cooldown set.
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();
    expect(posts).toBe(1);

    // Immediate re-triggers (mirroring the effect firing on every re-queue)
    // must NOT POST again while the conversation is in cooldown.
    useChatStore.getState().flushBackgroundQueues();
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(posts).toBe(1);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["flaky"]);
  });

  it("holds a rate-limited background send on the bounded retry policy, not the cooldown", async () => {
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_1", text: "throttled", conversationId: "conv_bg" }],
    });
    let posts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        posts += 1;
        return Promise.resolve(
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "Slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
        );
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await vi.waitFor(() =>
      expect(useChatStore.getState().queuedMessages[0]?.rateLimit).toMatchObject({
        retries: 1,
        resendAt: expect.any(Number),
      }),
    );
    expect(posts).toBe(1);
    // Held: the next triggers send nothing before the wait is over.
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(posts).toBe(1);

    // Out of time, it waits for the user's Retry instead of retrying forever.
    useChatStore.setState((s) => ({
      queuedMessages: s.queuedMessages.map((m) => ({
        ...m,
        rateLimit: {
          retries: 4,
          since: Date.now() - RATE_LIMITED_WAIT_MAX_MS + 1_000,
          resendAt: null,
          order: 1,
        },
      })),
    }));
    useChatStore.getState().flushBackgroundQueues();
    await vi.waitFor(() =>
      expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
    );
    expect(posts).toBe(2);
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    expect(posts).toBe(2);
  });

  it("stops a rate-limit resend that fails otherwise in the background, for an explicit retry", async () => {
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "was rate limited",
          conversationId: "conv_bg",
          rateLimit: { retries: 1, since: Date.now(), resendAt: null, order: 1 },
        },
      ],
    });
    let posts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        posts += 1;
        return mockResponse({}, { ok: false, status: 503 });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await vi.waitFor(() =>
      expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
    );
    expect(useChatStore.getState().queuedMessages[0]?.rateLimit).toMatchObject({
      failed: true,
      order: 1,
    });
    expect(posts).toBe(1);
  });

  it("keeps the usual cooldown for a background send only held behind a refused one", async () => {
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "waited behind",
          conversationId: "conv_bg",
          rateLimit: { retries: 0, resendAt: null, order: 2 },
        },
      ],
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        return mockResponse({}, { ok: false, status: 503 });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();

    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["waited behind"]);
    expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBeFalsy();
  });

  it("doesn't resend a background message whose wait outlasted the retry budget", async () => {
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "released late",
          conversationId: "conv_bg",
          rateLimit: { retries: 1, since: Date.now() - 61_000, resendAt: null, order: 1 },
        },
      ],
    });
    let posts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        posts += 1;
        return mockResponse({ queued: true, item_id: "item" });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await vi.waitFor(() =>
      expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
    );
    expect(posts).toBe(0);
    expect(useChatStore.getState().queuedMessages[0]).toMatchObject({ text: "released late" });
  });

  it("doesn't resend a background message whose uploads outlasted the retry budget", async () => {
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    const file = new File(["x"], "a.png", { type: "image/png" });
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        {
          queueId: "q_1",
          text: "slow upload",
          conversationId: "conv_bg",
          files: [file],
          rateLimit: { retries: 1, since: Date.now() - 59_000, resendAt: null, order: 1 },
        },
      ],
    });
    let releaseUpload = () => {};
    const uploadReleased = new Promise<void>((resolve) => {
      releaseUpload = resolve;
    });
    let uploads = 0;
    let posts = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_bg/resources/files") && init?.method === "POST") {
        uploads += 1;
        return uploadReleased.then(() =>
          mockResponse({
            id: "file_slow",
            name: "a.png",
            metadata: { filename: "a.png", bytes: 1, created_at: 0 },
          }),
        );
      }
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        posts += 1;
        return mockResponse({ queued: true, item_id: "item" });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await vi.waitFor(() => expect(uploads).toBe(1));
    // The upload finishes once the first refusal is past 60 s old.
    const realNow = Date.now.bind(Date);
    const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + 2_000);
    try {
      releaseUpload();
      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
    } finally {
      clock.mockRestore();
    }
    expect(posts).toBe(0);
    expect(useChatStore.getState().queuedMessages[0]).toMatchObject({
      text: "slow upload",
      files: [file],
    });
  });

  it("re-queues a failed head ahead of its own successors (FIFO preserved)", async () => {
    // conv_bg has two queued messages; only the head fails. It must land back
    // in front of its successor, not behind it.
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_1", text: "bg-first", conversationId: "conv_bg" },
        { queueId: "q_2", text: "bg-second", conversationId: "conv_bg" },
      ],
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        return mockResponse({}, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();

    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "bg-first",
      "bg-second",
    ]);
  });

  it("uploads an attachment then posts an image block referencing its file_id", async () => {
    // Mirrors send()'s two-phase sequence: upload the file → post the message
    // with the server-assigned file_id, one in-flight guard spanning both.
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_bg/resources/files") && init?.method === "POST") {
        return mockResponse({
          id: "file_bg_1",
          name: "shot.png",
          metadata: { filename: "shot.png", bytes: 4, created_at: 0 },
        });
      }
      return defaultFetchHandler(input, init);
    });
    const file = new File(["png!"], "shot.png", { type: "image/png" });
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_1", text: "see this", conversationId: "conv_bg", files: [file] },
      ],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();

    // The /events POST carries the image block (real id) followed by the text.
    const post = fetchMock.mock.calls.find(
      ([u, init]) =>
        String(u).endsWith("/v1/sessions/conv_bg/events") &&
        (init as RequestInit | undefined)?.method === "POST",
    );
    expect(post).toBeDefined();
    const content = JSON.parse((post![1] as RequestInit).body as string).data.content;
    expect(content).toEqual([
      { type: "input_image", file_id: "file_bg_1", filename: "shot.png" },
      { type: "input_text", text: "see this" },
    ]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("re-queues the message when the attachment upload fails", async () => {
    // A failure in the upload phase must re-queue + cool down exactly like a
    // failed POST — the guard spans upload and post together.
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    let events = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_bg/resources/files") && init?.method === "POST") {
        return mockResponse({}, { ok: false, status: 500 });
      }
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        events += 1;
      }
      return defaultFetchHandler(input, init);
    });
    const file = new File(["x"], "a.png", { type: "image/png" });
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_1", text: "with-image", conversationId: "conv_bg", files: [file] },
      ],
    });

    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();

    // Upload failed → no message posted, and the item is re-queued to retry.
    expect(events).toBe(0);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["with-image"]);
  });

  it("does not re-upload an attachment when a retry follows a post-phase failure", async () => {
    // Upload succeeds but the post fails → re-queued on cooldown. The retry
    // must reuse the already-uploaded file_id, not upload the blob again (which
    // would orphan the first one server-side).
    seedConversationsCache([conv("conv_active", "running"), conv("conv_bg", "idle")]);
    let uploads = 0;
    let failPost = true;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_bg/resources/files") && init?.method === "POST") {
        uploads += 1;
        return mockResponse({
          id: "file_bg_dedupe",
          name: "shot.png",
          metadata: { filename: "shot.png", bytes: 4, created_at: 0 },
        });
      }
      if (/\/v1\/sessions\/conv_bg\/events$/.test(url) && init?.method === "POST") {
        if (failPost) return mockResponse({}, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });
    const file = new File(["png!"], "shot.png", { type: "image/png" });
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_1", text: "see this", conversationId: "conv_bg", files: [file] },
      ],
    });

    // First attempt: upload lands, post fails → re-queued.
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();
    expect(uploads).toBe(1);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["see this"]);

    // Retry (post now succeeds): the upload must NOT run again. Re-init clears
    // the post-failure cooldown (same query client → seeded cache persists)
    // without touching the queue or the File→upload cache.
    failPost = false;
    initChatStore(client);
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();
    expect(uploads).toBe(1);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
    // The message that finally posted carries the original uploaded id.
    const posted = fetchMock.mock.calls
      .filter(
        ([u, init]) =>
          String(u).endsWith("/v1/sessions/conv_bg/events") &&
          (init as RequestInit | undefined)?.method === "POST",
      )
      .map(([, init]) => JSON.parse((init as RequestInit).body as string).data.content)
      .at(-1);
    expect(posted).toContainEqual({
      type: "input_image",
      file_id: "file_bg_dedupe",
      filename: "shot.png",
    });
  });

  it("serializes a background flush behind an in-flight foreground send to the SAME conversation", async () => {
    // The navigate-away race: a send() for conv_a is still in flight (its
    // /events POST held open) when the user switches away and conv_a's
    // remaining queue hands off to the background flush. Both POST paths take a
    // slot on conv_a's send chain, so the background POST cannot overtake the
    // foreground one — messages reach the runner in submission order.
    seedConversationsCache([conv("conv_a", "idle"), conv("conv_other", "idle")]);
    useChatStore.setState({
      conversationId: "conv_a",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
    });

    // Hold conv_a's first POST open and record delivery order.
    const delivered: string[] = [];
    let releaseForeground: () => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_a/events" && init?.method === "POST") {
        const body = JSON.parse((init as RequestInit).body as string);
        const text = (body.data?.content ?? []).find(
          (b: { type: string }) => b.type === "input_text",
        )?.text;
        delivered.push(text);
        if (text === "fg-msg") {
          return new Promise<Response>((resolve) => {
            releaseForeground = () => resolve(mockResponse({ queued: true, item_id: "ci_fg" }));
          });
        }
        return mockResponse({ queued: true, item_id: "ci_bg" });
      }
      return defaultFetchHandler(input, init);
    });

    // Foreground send() takes conv_a's first chain slot; its POST is held open.
    const fg = useChatStore.getState().send("fg-msg", "agent_xyz");
    await tick();
    expect(delivered).toEqual(["fg-msg"]);

    // User navigates away; conv_a's queued follow-up now drains via the
    // background path. It must NOT overtake the in-flight foreground POST.
    useChatStore.setState({
      conversationId: "conv_other",
      queuedMessages: [{ queueId: "q_1", text: "bg-msg", conversationId: "conv_a" }],
    });
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();
    expect(delivered).toEqual(["fg-msg"]);

    // Release the foreground POST → the background POST is free to deliver.
    releaseForeground();
    await fg;
    await tick();
    await tick();
    expect(delivered).toEqual(["fg-msg", "bg-msg"]);
  });

  it("does not block a background flush behind a send to a DIFFERENT conversation", async () => {
    // Ordering is only meaningful within one conversation: the runner appends
    // per session. A stalled send to the conversation being viewed must not
    // delay an unrelated conversation's queued message — that was a
    // head-of-line block from serializing every POST through one global chain.
    seedConversationsCache([conv("conv_active", "idle"), conv("conv_bg", "idle")]);
    useChatStore.setState({
      conversationId: "conv_active",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
      queuedMessages: [{ queueId: "q_1", text: "bg-msg", conversationId: "conv_bg" }],
    });

    const delivered: string[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_active/events" && init?.method === "POST") {
        delivered.push("foreground");
        // Never resolves: conv_active's POST stays in flight for the whole test.
        return new Promise<Response>(() => {});
      }
      if (url === "/v1/sessions/conv_bg/events" && init?.method === "POST") {
        delivered.push("background");
        return mockResponse({ queued: true, item_id: "ci_bg" });
      }
      return defaultFetchHandler(input, init);
    });

    void useChatStore.getState().send("fg-msg", "agent_xyz");
    await tick();
    expect(delivered).toEqual(["foreground"]);

    // conv_bg delivers while conv_active's POST is still hanging.
    useChatStore.getState().flushBackgroundQueues();
    await tick();
    await tick();
    expect(delivered).toEqual(["foreground", "background"]);
  });

  it("does not serialize sends across different conversations", async () => {
    // Ordering only means anything WITHIN a conversation. A single global chain
    // let one stalled POST wedge every session in the tab, so a POST held open
    // for conv_a must not delay a send to conv_b.
    seedConversationsCache([conv("conv_a", "idle"), conv("conv_b", "idle")]);
    useChatStore.setState({
      conversationId: "conv_a",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
      queuedMessages: [],
    });

    const delivered: string[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_a/events" && init?.method === "POST") {
        delivered.push("conv_a");
        // Never settles — conv_a's chain stays occupied for the whole test.
        return new Promise<Response>(() => {});
      }
      if (url === "/v1/sessions/conv_b/events" && init?.method === "POST") {
        delivered.push("conv_b");
        return mockResponse({ queued: true, item_id: "ci_b" });
      }
      return defaultFetchHandler(input, init);
    });

    void useChatStore.getState().send("a-msg", "agent_xyz");
    await tick();
    expect(delivered).toEqual(["conv_a"]);

    useChatStore.setState({ conversationId: "conv_b" });
    void useChatStore.getState().send("b-msg", "agent_xyz");
    await tick();
    await tick();
    expect(delivered).toEqual(["conv_a", "conv_b"]);
  });

  it("releases the chain when a prior send's POST never settles", async () => {
    // postEvent issues its fetch with no timeout, so a connection that dies
    // mid-flight never settles and that send's `finally` never runs. The wait on
    // the prior send is bounded so the next send to the SAME conversation still
    // goes out — otherwise the composer queues forever with no error and no
    // recovery short of a page reload.
    vi.useFakeTimers();
    try {
      seedConversationsCache([conv("conv_a", "idle")]);
      useChatStore.setState({
        conversationId: "conv_a",
        boundAgentId: "agent_xyz",
        abortController: new AbortController(),
        status: "idle",
        sessionStatus: "idle",
        queuedMessages: [],
      });

      const delivered: string[] = [];
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === "/v1/sessions/conv_a/events" && init?.method === "POST") {
          const text = JSON.parse(init.body as string).data.content[0].text;
          delivered.push(text);
          if (text === "hung") return new Promise<Response>(() => {});
          return mockResponse({ queued: true, item_id: "ci_ok" });
        }
        return defaultFetchHandler(input, init);
      });

      void useChatStore.getState().send("hung", "agent_xyz");
      await vi.advanceTimersByTimeAsync(1);
      expect(delivered).toEqual(["hung"]);

      // Second send parks behind the hung one until the bounded wait expires.
      void useChatStore.getState().send("after", "agent_xyz");
      await vi.advanceTimersByTimeAsync(1);
      expect(delivered).toEqual(["hung"]);

      // A legitimately slow POST (runner session-init, sandbox-host wake) must
      // still keep its ordering — the bound sits above those, not under them.
      await vi.advanceTimersByTimeAsync(120_000);
      expect(delivered).toEqual(["hung"]);

      await vi.advanceTimersByTimeAsync(60_000);
      expect(delivered).toEqual(["hung", "after"]);
    } finally {
      vi.useRealTimers();
    }
  });

  /** Answer conv_bg's /events POSTs with a 503 `sandbox_starting`; other requests as usual. */
  const refuseBackgroundSendsAsSandboxStarting = () =>
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
        return mockResponse(
          {
            error: {
              code: "sandbox_starting",
              message: "The session's sandbox is still starting.",
            },
          },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });
  const heldForSandbox = () =>
    useChatStore
      .getState()
      .queuedMessages.map((m) => [m.stableId, m.waitingForHost === true, m.requiresRetry === true]);
  const backgroundErrors = () =>
    conversationRegistry
      .peek("conv_bg")!
      .getState()
      .blocks.filter((b) => b.type === "error");

  it("holds a background send while its sandbox starts and resends it on a timer while the host reads offline", async () => {
    vi.useFakeTimers();
    refuseBackgroundSendsAsSandboxStarting();
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_s1", text: "one", stableId: "s1", conversationId: "conv_bg" },
        { queueId: "q_s2", text: "two", stableId: "s2", conversationId: "conv_bg" },
      ],
    });

    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);

    expect(backgroundPosts()).toEqual([{ stableId: "s1", hold: "on" }]);
    expect(heldForSandbox()).toEqual([
      ["s1", true, false],
      ["s2", false, false],
    ]);
    expect(backgroundErrors()).toMatchObject([
      {
        code: "sandbox_starting",
        level: "info",
        title: "Waiting for sandbox",
        // The chat's own text: the server's refusal promises no resend.
        message:
          "The session's sandbox is still starting. Your message will be sent when it is ready.",
      },
    ]);
    // The host still reads offline, so only the resend timer sends it again.
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS - 2);
    expect(backgroundPosts()).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(2);
    expect(backgroundPosts()).toEqual([
      { stableId: "s1", hold: "on" },
      { stableId: "s1", hold: "on" },
    ]);
    expect(heldForSandbox()).toEqual([
      ["s1", true, false],
      ["s2", false, false],
    ]);
    // One notice for the whole hold.
    expect(backgroundErrors()).toHaveLength(1);
  });

  it("fails a background send once the sandbox has still not started after the wait", async () => {
    vi.useFakeTimers();
    refuseBackgroundSendsAsSandboxStarting();
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_s1", text: "one", stableId: "s1", conversationId: "conv_bg" },
        { queueId: "q_s2", text: "two", stableId: "s2", conversationId: "conv_bg" },
      ],
    });
    useChatStore.getState().flushBackgroundQueues();
    for (let elapsed = 0; elapsed <= 20 * 60_000; elapsed += SANDBOX_HOLD_RETRY_MS) {
      // eslint-disable-next-line no-await-in-loop -- each resend settles before the next.
      await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS - 1);
      // Keep the sidebar rows cached, as the open sidebar would.
      seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
      // eslint-disable-next-line no-await-in-loop -- each resend settles before the next.
      await vi.advanceTimersByTimeAsync(1);
    }

    expect(heldForSandbox()).toEqual([
      ["s1", false, true],
      ["s2", false, false],
    ]);
    expect(backgroundErrors().at(-1)).toMatchObject({
      message: "The sandbox did not finish starting. Your message was not sent.",
      code: "",
    });
    const posts = backgroundPosts();
    expect(new Set(posts.map((post) => post.stableId))).toEqual(new Set(["s1"]));
    // Bounded: about one resend per retry interval, and none once it gave up.
    expect(posts.length).toBeLessThanOrEqual((20 * 60_000) / SANDBOX_HOLD_RETRY_MS + 2);
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(10 * SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toHaveLength(posts.length);
  });

  it("fails a sandbox-held background send its session was too busy to resend by the deadline", async () => {
    vi.useFakeTimers();
    refuseBackgroundSendsAsSandboxStarting();
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [{ queueId: "q_s1", text: "one", stableId: "s1", conversationId: "conv_bg" }],
    });
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(1);
    expect(heldForSandbox()).toEqual([["s1", true, false]]);

    // The session turns busy, so no resend leaves before the wait runs out.
    const busy = { ...conv("conv_bg", "running"), host_online: false };
    for (let elapsed = 0; elapsed <= 20 * 60_000; elapsed += SANDBOX_HOLD_RETRY_MS) {
      seedConversationsCache([conv("conv_active", "running"), busy]);
      // eslint-disable-next-line no-await-in-loop -- each timer fire settles before the next.
      await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);
    }

    expect(backgroundPosts()).toHaveLength(1);
    expect(heldForSandbox()).toEqual([["s1", false, true]]);
    expect(backgroundErrors().at(-1)).toMatchObject({
      message: "The sandbox did not finish starting. Your message was not sent.",
    });
  });

  it.each([false, true])(
    "fails sandbox work on a launch failure (released while busy: %s)",
    async (released) => {
      vi.useFakeTimers();
      refuseBackgroundSendsAsSandboxStarting();
      const entry = conversationRegistry.acquire("conv_bg");
      seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
      useChatStore.setState({
        conversationId: "conv_active",
        queuedMessages: [
          { queueId: "q_s1", text: "one", stableId: "s1", conversationId: "conv_bg" },
          { queueId: "q_s2", text: "two", stableId: "s2", conversationId: "conv_bg" },
        ],
      });
      useChatStore.getState().flushBackgroundQueues();
      await vi.advanceTimersByTimeAsync(1);
      expect(heldForSandbox()[0]).toEqual(["s1", true, false]);
      if (released) {
        seedConversationsCache([
          conv("conv_active", "running"),
          { ...hostRow("conv_bg", false), status: "running" },
        ]);
        await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);
        expect(heldForSandbox()[0]).toEqual(["s1", false, false]);
      }

      entry.setState({ sandboxStatus: { stage: "failed", error: "quota exceeded" } });

      expect(heldForSandbox()).toEqual([
        ["s1", false, true],
        ["s2", false, false],
      ]);
      expect(backgroundErrors().at(-1)).toMatchObject({
        message: "The session's managed sandbox failed to launch: quota exceeded",
      });
      useChatStore.getState().flushBackgroundQueues();
      await vi.advanceTimersByTimeAsync(5 * SANDBOX_HOLD_RETRY_MS);
      expect(backgroundPosts()).toHaveLength(1);
    },
  );

  it.each([
    { background: false, failureTiming: "before send" },
    { background: true, failureTiming: "before send" },
    { background: false, failureTiming: "during response" },
    { background: true, failureTiming: "during response" },
  ])(
    "keeps only preexisting sandbox failures obsolete ($failureTiming, background: $background)",
    async ({ background, failureTiming }) => {
      vi.useFakeTimers();
      if (!background) {
        seedSession("conv_bg");
        await useChatStore.getState().switchTo("conv_bg");
      }
      const entry = conversationRegistry.acquire("conv_bg");
      if (failureTiming === "before send") {
        entry.setState({ sandboxStatus: { stage: "failed", error: "old failure" } });
      }
      let answerPost: ((response: Response) => void) | null = null;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
          return new Promise<Response>((resolve) => {
            answerPost = resolve;
          });
        }
        return defaultFetchHandler(input, init);
      });
      let sent: Promise<void> | undefined;
      if (background) {
        seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
        useChatStore.setState({
          conversationId: "conv_active",
          queuedMessages: [
            { queueId: "q_s1", text: "hello", stableId: "s1", conversationId: "conv_bg" },
          ],
        });
        useChatStore.getState().flushBackgroundQueues();
      } else {
        sent = useChatStore.getState().send("hello", "agent_xyz");
      }
      await vi.advanceTimersByTimeAsync(1);
      if (failureTiming === "during response") {
        entry.setState({ sandboxStatus: { stage: "failed", error: "quota exceeded" } });
      }
      answerPost!(
        await mockResponse(
          { error: { code: "sandbox_starting", message: "Still starting." } },
          { ok: false, status: 503 },
        ),
      );
      await sent;
      await vi.advanceTimersByTimeAsync(1);
      if (failureTiming === "before send") {
        expect(useChatStore.getState().queuedMessages).toMatchObject([{ waitingForHost: true }]);
        entry.setState({ sandboxStatus: { stage: "failed", error: "quota exceeded" } });
      }

      expect(useChatStore.getState().queuedMessages).toMatchObject([{ requiresRetry: true }]);
      expect(backgroundErrors().at(-1)).toMatchObject({
        message: "The session's managed sandbox failed to launch: quota exceeded",
      });
      await vi.advanceTimersByTimeAsync(5 * SANDBOX_HOLD_RETRY_MS);
      expect(backgroundPosts()).toHaveLength(1);
    },
  );

  it("fails a sandbox-held background send when the launch fails while the resend is in flight", async () => {
    vi.useFakeTimers();
    let answerResend: ((response: Response) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
        if (backgroundPosts().length === 1) {
          return mockResponse(
            { error: { code: "sandbox_starting", message: "Still starting." } },
            { ok: false, status: 503 },
          );
        }
        // The resend parks on the server's launch wait until the launch fails.
        return new Promise<Response>((resolve) => {
          answerResend = resolve;
        });
      }
      return defaultFetchHandler(input, init);
    });
    conversationRegistry.acquire("conv_bg");
    seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
    useChatStore.setState({
      conversationId: "conv_active",
      queuedMessages: [
        { queueId: "q_s1", text: "one", stableId: "s1", conversationId: "conv_bg" },
        { queueId: "q_s2", text: "two", stableId: "s2", conversationId: "conv_bg" },
      ],
    });
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toHaveLength(2);

    answerResend!(
      await mockResponse(
        {
          error: {
            code: "runner_unavailable",
            message: "The session's managed sandbox failed to launch: quota exceeded",
          },
        },
        { ok: false, status: 503 },
      ),
    );
    await vi.advanceTimersByTimeAsync(1);

    expect(heldForSandbox()).toEqual([
      ["s1", false, true],
      ["s2", false, false],
    ]);
    expect(backgroundErrors().at(-1)).toMatchObject({
      message: "The session's managed sandbox failed to launch: quota exceeded",
    });
    // No more resends, so no more launches.
    useChatStore.getState().flushBackgroundQueues();
    await vi.advanceTimersByTimeAsync(5 * SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toHaveLength(2);
  });

  it("fails the open session's sandbox-held send when its resend finds the launch failed", async () => {
    vi.useFakeTimers();
    seedSession("conv_bg");
    await useChatStore.getState().switchTo("conv_bg");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
        return backgroundPosts().length === 1
          ? mockResponse(
              { error: { code: "sandbox_starting", message: "Still starting." } },
              { ok: false, status: 503 },
            )
          : mockResponse(
              {
                error: {
                  code: "runner_unavailable",
                  message: "The session's managed sandbox failed to launch: quota exceeded",
                },
              },
              { ok: false, status: 503 },
            );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("hello", "agent_xyz");
    await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);

    expect(backgroundPosts()).toHaveLength(2);
    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { conversationId: "conv_bg", text: "hello", requiresRetry: true },
    ]);
    expect(
      useChatStore
        .getState()
        .blocks.filter((b) => b.type === "error")
        .at(-1),
    ).toMatchObject({ message: "The session's managed sandbox failed to launch: quota exceeded" });
    await vi.advanceTimersByTimeAsync(5 * SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toHaveLength(2);
  });

  it.each([
    { code: "host_offline", background: false },
    { code: "rate_limited", background: false },
    { code: "host_offline", background: true },
    { code: "rate_limited", background: true },
  ])(
    "keeps the sandbox deadline after $code (background: $background)",
    async ({ code, background }) => {
      vi.useFakeTimers();
      refuseBackgroundSendsAsSandboxStarting();
      if (background) {
        conversationRegistry.acquire("conv_bg");
        seedConversationsCache([conv("conv_active", "running"), hostRow("conv_bg", false)]);
        useChatStore.setState({
          conversationId: "conv_active",
          queuedMessages: [
            { queueId: "q_s1", text: "hello", stableId: "s1", conversationId: "conv_bg" },
          ],
        });
        useChatStore.getState().flushBackgroundQueues();
        await vi.advanceTimersByTimeAsync(1);
      } else {
        seedSession("conv_bg");
        await useChatStore.getState().switchTo("conv_bg");
        await useChatStore.getState().send("hello", "agent_xyz");
      }
      const deadline = useChatStore.getState().queuedMessages[0]!.sandboxStartDeadline;
      const stableId = useChatStore.getState().queuedMessages[0]!.stableId;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (/\/v1\/sessions\/conv_bg\/events$/.test(String(input)) && init?.method === "POST") {
          return Promise.resolve(
            new Response(JSON.stringify({ error: { code, message: "Not accepted." } }), {
              status: code === "host_offline" ? 503 : 429,
              headers: { "Content-Type": "application/json", "Retry-After": "1" },
            }),
          );
        }
        return defaultFetchHandler(input, init);
      });

      await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);

      expect(backgroundPosts()).toHaveLength(2);
      expect(useChatStore.getState().queuedMessages).toMatchObject([
        { stableId, sandboxStartDeadline: deadline },
      ]);
      // Another refusal must not extend the original sandbox wait budget.
      vi.setSystemTime(deadline!);
      await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);
      expect(useChatStore.getState().queuedMessages).toMatchObject([{ requiresRetry: true }]);
    },
  );

  it("holds the open session's send while its sandbox starts and resends it on a timer", async () => {
    vi.useFakeTimers();
    seedSession("conv_bg");
    await useChatStore.getState().switchTo("conv_bg");
    refuseBackgroundSendsAsSandboxStarting();

    await useChatStore.getState().send("hello", "agent_xyz");

    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { conversationId: "conv_bg", waitingForHost: true, text: "hello" },
    ]);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toMatchObject([
      { code: "sandbox_starting", level: "info", title: "Waiting for sandbox" },
    ]);
    const [first] = backgroundPosts();
    await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toEqual([first, first]);
    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { conversationId: "conv_bg", waitingForHost: true, text: "hello" },
    ]);

    // Still starting once the wait has run out: the message waits for the user's Retry.
    vi.setSystemTime(Date.now() + 20 * 60_000);
    await vi.advanceTimersByTimeAsync(SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toEqual([first, first, first]);
    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { conversationId: "conv_bg", text: "hello", requiresRetry: true },
    ]);
    expect(
      useChatStore
        .getState()
        .blocks.filter((b) => b.type === "error")
        .at(-1),
    ).toMatchObject({
      message: "The sandbox did not finish starting. Your message was not sent.",
      // No "Resume session" on the card: the queue row's Retry resends the message.
      code: "",
    });
    await vi.advanceTimersByTimeAsync(5 * SANDBOX_HOLD_RETRY_MS);
    expect(backgroundPosts()).toHaveLength(3);
  });
});

describe("chatStore — attributing pre-turn blocks to the turn", () => {
  const block = (itemId: string | null, responseId: string, text: string): AnyBlock => ({
    type: "text_done",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId, itemId },
    fullText: text,
    hasCodeBlocks: false,
  });

  it("adopts the trailing turn-id-less run when the turn is named", () => {
    // Codex opens its reasoning block ~2s before the `running` edge that
    // carries the turn id, so those blocks are stamped with an empty id
    // and would render as a bubble of their own beside the turn.
    useChatStore.setState({
      conversationId: "conv_abc",
      activeResponse: null,
      blocks: [
        block("m_old", "codex_prev", "previous turn answer"),
        block(null, "", "Thinking…"),
        block(null, "", "…still thinking"),
      ],
    });

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "running",
      responseId: "codex_now",
    });

    const rids = useChatStore.getState().blocks.map((b) => b.ctx.responseId);
    // The prior turn is untouched; both pre-turn blocks join the new turn.
    expect(rids).toEqual(["codex_prev", "codex_now", "codex_now"]);
  });

  it("leaves blocks alone when none are unattributed", () => {
    const blocks = [block("m1", "codex_prev", "answer")];
    useChatStore.setState({ conversationId: "conv_abc", activeResponse: null, blocks });

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "running",
      responseId: "codex_now",
    });

    // Same array identity — no needless rebuild (bubble memoization).
    expect(useChatStore.getState().blocks).toBe(blocks);
  });

  it("does not reach past an attributed block into older history", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      activeResponse: null,
      blocks: [
        block(null, "", "orphan from an older turn"),
        block("m_old", "codex_prev", "previous turn answer"),
        block(null, "", "Thinking…"),
      ],
    });

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "running",
      responseId: "codex_now",
    });

    const rids = useChatStore.getState().blocks.map((b) => b.ctx.responseId);
    expect(rids).toEqual(["", "codex_prev", "codex_now"]);
  });
});

describe("chatStore — compaction spinner follows its turn", () => {
  // Only a terminal compaction event otherwise clears the "Compacting…"
  // spinner, and the stream never replays one. The spinner belongs to the
  // turn it ran in, or to the turn that starts after it, and goes when that
  // turn settles.
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];

  const spinner = (responseId: string): AnyBlock => ({
    type: "compaction_loading",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId, itemId: null },
  });

  const spinnerIds = () =>
    useChatStore
      .getState()
      .blocks.filter((b) => b.type === "compaction_loading")
      .map((b) => b.ctx.responseId);

  function startPump(conversationId: string) {
    useChatStore.setState({ conversationId, blocks: [], activeResponse: null, status: "idle" });
    const sink = pushableStream();
    const controller = new AbortController();
    void pumpStreamEvents(conversationId, sink.stream, controller, setState, getState, {
      schedule: (flush) => flush(),
      cancel: () => {},
    });
    return { sink, controller };
  }

  const turnEvent = (type: string, id: string) =>
    sse(type, {
      id,
      status: type === "response.completed" ? "completed" : "in_progress",
      output: [],
    });

  it("keeps a /compact spinner published before its turn until compaction completes", async () => {
    // The runner announces an idle `/compact` before it dispatches the turn
    // that compacts, so the spinner carries the previous turn's id when the
    // compact turn starts under a new one.
    const { sink, controller } = startPump("conv_compact_preturn");
    sink.push(turnEvent("response.created", "resp_prev"));
    sink.push(turnEvent("response.completed", "resp_prev"));
    sink.push(sse("response.compaction.in_progress", {}));
    sink.push(turnEvent("response.in_progress", "resp_compact"));
    await tick();

    expect(spinnerIds()).toEqual(["resp_compact"]);

    sink.push(sse("response.compaction.completed", {}));
    await tick();
    expect(useChatStore.getState().blocks.some((b) => b.type === "compaction")).toBe(true);

    sink.push(turnEvent("response.completed", "resp_compact"));
    await tick();
    expect(spinnerIds()).toEqual([]);

    controller.abort();
  });

  it("clears a pre-turn spinner when its compact turn settles without a terminal event", async () => {
    const { sink, controller } = startPump("conv_compact_dropped");
    sink.push(turnEvent("response.created", "resp_prev"));
    sink.push(turnEvent("response.completed", "resp_prev"));
    sink.push(sse("response.compaction.in_progress", {}));
    sink.push(turnEvent("response.in_progress", "resp_compact"));
    sink.push(turnEvent("response.completed", "resp_compact"));
    await tick();

    expect(spinnerIds()).toEqual([]);

    controller.abort();
  });

  it("clears a spinner when the turn it ran in settles without a terminal event", async () => {
    const { sink, controller } = startPump("conv_turn_dropped");
    sink.push(turnEvent("response.created", "resp_turn"));
    sink.push(sse("response.compaction.in_progress", {}));
    await tick();
    expect(spinnerIds()).toEqual(["resp_turn"]);

    sink.push(turnEvent("response.completed", "resp_turn"));
    await tick();
    expect(spinnerIds()).toEqual([]);
    expect(useChatStore.getState().activeResponse?.state).toBe("completed");

    controller.abort();
  });

  it("keeps a spinner published after its turn settled when that terminal repeats", async () => {
    const { sink, controller } = startPump("conv_turn_repeat");
    sink.push(turnEvent("response.created", "resp_done"));
    sink.push(turnEvent("response.completed", "resp_done"));
    sink.push(sse("response.compaction.in_progress", {}));
    sink.push(turnEvent("response.completed", "resp_done"));
    await tick();

    expect(spinnerIds()).toEqual(["resp_done"]);

    controller.abort();
  });

  it.each([
    { edge: "a named idle", status: "idle", named: true },
    { edge: "a bare idle", status: "idle", named: false },
    { edge: "a named waiting", status: "waiting", named: true },
  ] as const)(
    "clears a native turn's spinner on $edge that settles the turn",
    ({ status, named }) => {
      useChatStore.setState({
        conversationId: "conv_native",
        activeResponse: { responseId: "codex_turn_1", state: "streaming", error: null },
        blocks: [spinner("codex_turn_1")],
      });

      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_native",
        status,
        ...(named ? { responseId: "codex_turn_1" } : {}),
      });

      expect(spinnerIds()).toEqual([]);
      expect(useChatStore.getState().activeResponse?.state).toBe("completed");
    },
  );

  const nativeStatus = (status: string, responseId: string) =>
    sse("session.status", {
      conversation_id: "conv_native_frame",
      status,
      response_id: responseId,
    });

  it.each([
    {
      edge: "the turn's idle edge",
      before: [],
      after: [nativeStatus("idle", "codex_turn_1")],
      settled: "completed",
    },
    {
      edge: "the turn's stop",
      before: [],
      after: [
        sse("session.interrupted", {
          type: "session.interrupted",
          data: { requested_at: 1704067200, response_id: "codex_turn_1" },
        }),
      ],
      settled: "cancelled",
    },
    {
      // Progress announced after the turn settled, ahead of the next turn.
      edge: "the next turn's start",
      before: [nativeStatus("idle", "codex_turn_1")],
      after: [nativeStatus("running", "codex_turn_2"), nativeStatus("idle", "codex_turn_2")],
      settled: "completed",
    },
  ])(
    "clears a spinner still awaiting its frame flush when $edge lands first",
    async ({ before, after, settled }) => {
      useChatStore.setState({
        conversationId: "conv_native_frame",
        blocks: [],
        activeResponse: null,
      });
      const sink = pushableStream();
      const controller = new AbortController();
      let pendingFlush: (() => void) | null = null;
      void pumpStreamEvents("conv_native_frame", sink.stream, controller, setState, getState, {
        schedule: (flush) => {
          pendingFlush = flush;
        },
        cancel: () => {
          pendingFlush = null;
        },
      });

      sink.push(nativeStatus("running", "codex_turn_1"));
      // The turn's first content paints at once; the spinner after it waits
      // for the next frame, and the turn edge arrives before that frame.
      sink.push(
        sse("response.output_item.done", {
          item: {
            type: "message",
            role: "assistant",
            id: "msg_frame",
            response_id: "codex_turn_1",
            content: [{ type: "output_text", text: "Working on it" }],
          },
        }),
      );
      before.forEach((frame) => sink.push(frame));
      sink.push(sse("response.compaction.in_progress", {}));
      after.forEach((frame) => sink.push(frame));
      await tick();
      (pendingFlush as (() => void) | null)?.();

      expect(useChatStore.getState().activeResponse?.state).toBe(settled);
      expect(spinnerIds()).toEqual([]);

      controller.abort();
    },
  );

  it("clears a turn's spinner when the turn is stopped", () => {
    useChatStore.setState({
      conversationId: "conv_native",
      activeResponse: { responseId: "claude_turn_1", state: "streaming", error: null },
      blocks: [spinner("claude_turn_1")],
    });

    handleSessionEvent({
      type: "session_interrupted",
      requestedAt: 0,
      responseId: "claude_turn_1",
    });

    expect(spinnerIds()).toEqual([]);
    expect(useChatStore.getState().activeResponse?.state).toBe("cancelled");
  });

  it("keeps a spinner shown after a stop through the stopped turn's terminal edges", () => {
    useChatStore.setState({
      conversationId: "conv_native",
      activeResponse: {
        responseId: "claude_turn_1",
        state: "cancelled",
        error: null,
        completedAt: Date.now(),
      },
      blocks: [spinner("claude_turn_1")],
    });

    handleSessionEvent({ type: "session_status", conversationId: "conv_native", status: "idle" });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_native",
      status: "idle",
      responseId: "claude_turn_1",
    });

    expect(spinnerIds()).toEqual(["claude_turn_1"]);
  });

  it("keeps a spinner that started after the turn settled", () => {
    // A claude-native `/compact` compacts without a turn of its own, so the
    // spinner carries the finished turn's id and later edges must spare it.
    useChatStore.setState({
      conversationId: "conv_native",
      activeResponse: {
        responseId: "claude_turn_1",
        state: "completed",
        error: null,
        completedAt: Date.now(),
      },
      blocks: [spinner("claude_turn_1")],
    });

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_native",
      status: "waiting",
      responseId: "claude_turn_1",
    });
    handleSessionEvent({ type: "session_status", conversationId: "conv_native", status: "idle" });

    expect(spinnerIds()).toEqual(["claude_turn_1"]);
  });

  it("hands a leftover spinner to the next turn, which clears it when it settles", () => {
    useChatStore.setState({
      conversationId: "conv_native",
      activeResponse: {
        responseId: "claude_turn_1",
        state: "completed",
        error: null,
        completedAt: Date.now(),
      },
      blocks: [spinner("claude_turn_1")],
    });

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_native",
      status: "running",
      responseId: "claude_turn_2",
    });
    expect(spinnerIds()).toEqual(["claude_turn_2"]);

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_native",
      status: "idle",
      responseId: "claude_turn_2",
    });
    expect(spinnerIds()).toEqual([]);
  });
});

describe("chatStore — origin-wide stream slots", () => {
  it("holds one slot per live stream while within budget", async () => {
    const slots = makeFakeSlotManager({ capacity: 5 });
    setStreamSlotManagerForTest(slots);
    seedSession("conv_a", []);
    seedSession("conv_b", []);

    await useChatStore.getState().switchTo("conv_a");
    await useChatStore.getState().switchTo("conv_b");

    // Both stream, neither over budget: one held slot each.
    expect(slots.heldByTab()).toBe(2);
    expect(useChatStore.getState().streamBudgetExceeded).toBe(false);
    expect(conversationRegistry.has("conv_a")).toBe(true);
    expect(conversationRegistry.has("conv_b")).toBe(true);
  });

  it("reclaims this tab's own LRU background stream when the origin is saturated", async () => {
    // Two total slots. Opening a third conversation can't take a free slot, so
    // the tab evicts its own oldest background stream (conv_a) to make room —
    // no banner, because it stayed within budget by reclaiming its own.
    const slots = makeFakeSlotManager({ capacity: 2 });
    setStreamSlotManagerForTest(slots);
    for (const id of ["conv_a", "conv_b", "conv_c"]) seedSession(id, []);

    await useChatStore.getState().switchTo("conv_a");
    await useChatStore.getState().switchTo("conv_b");
    await useChatStore.getState().switchTo("conv_c");

    expect(conversationRegistry.has("conv_a")).toBe(false); // evicted (LRU)
    expect(conversationRegistry.has("conv_b")).toBe(true);
    expect(conversationRegistry.has("conv_c")).toBe(true);
    expect(slots.heldByTab()).toBe(2); // exactly the budget, no more
    expect(useChatStore.getState().streamBudgetExceeded).toBe(false);
  });

  it("opens the active conversation over budget, with the banner, when a fresh tab finds every slot held by others", async () => {
    // Every slot held by other tabs; this fresh tab has nothing of its own to
    // reclaim. The conversation must still open (you have to be able to use
    // what you're looking at), and the too-many-tabs banner is raised.
    const slots = makeFakeSlotManager({ capacity: 3, externallyHeld: 3 });
    setStreamSlotManagerForTest(slots);
    seedSession("conv_new_tab", []);

    await useChatStore.getState().switchTo("conv_new_tab");

    expect(useChatStore.getState().conversationId).toBe("conv_new_tab");
    expect(useChatStore.getState().abortController).not.toBeNull(); // stream opened
    expect(slots.heldByTab()).toBe(0); // over budget — no slot held
    expect(useChatStore.getState().streamBudgetExceeded).toBe(true);
  });

  it("re-shows the banner on a fresh over-budget episode after the user dismissed it", async () => {
    const slots = makeFakeSlotManager({ capacity: 2, externallyHeld: 2 });
    setStreamSlotManagerForTest(slots);
    for (const id of ["conv_a", "conv_b", "conv_c"]) seedSession(id, []);

    // Fresh tab, every slot held elsewhere → over budget + banner.
    await useChatStore.getState().switchTo("conv_a");
    expect(useChatStore.getState().streamBudgetExceeded).toBe(true);

    useChatStore.getState().dismissStreamBudgetBanner();
    expect(useChatStore.getState().streamBudgetBannerDismissed).toBe(true);

    // A tab closes → a slot frees; the next open takes it and the episode ends.
    slots.setExternallyHeld(1);
    await useChatStore.getState().switchTo("conv_b");
    expect(useChatStore.getState().streamBudgetExceeded).toBe(false);

    // Origin saturates again → a NEW episode re-shows the banner (un-dismissed).
    slots.setExternallyHeld(2);
    await useChatStore.getState().switchTo("conv_c");
    expect(useChatStore.getState().streamBudgetExceeded).toBe(true);
    expect(useChatStore.getState().streamBudgetBannerDismissed).toBe(false);
  });
});

it("renders one named error for metadata-less runner failure and status frames", async () => {
  useChatStore.setState({
    conversationId: "conv_metadata_less",
    boundAgentName: "release-reviewer",
    blocks: [],
  });
  const sink = pushableStream();
  const controller = new AbortController();
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];
  const immediate: FrameScheduler = { schedule: (cb) => cb(), cancel: () => {} };
  void pumpStreamEvents(
    "conv_metadata_less",
    sink.stream,
    controller,
    setState,
    getState,
    immediate,
  );
  try {
    sink.push(
      sse("response.in_progress", {
        id: "resp_metadata_less",
        model: "release-reviewer",
        status: "in_progress",
      }),
    );
    await tick();
    const error = { code: "RuntimeError", message: "Harness stopped." };
    sink.push(sse("response.failed", { source: "harness", response: { status: "failed", error } }));
    await tick();
    sink.push(
      sse("session.status", { conversation_id: "conv_metadata_less", status: "failed", error }),
    );
    await tick();

    const state = useChatStore.getState();
    expect(state.blocks.filter((block) => block.type === "error")).toMatchObject([
      {
        ...error,
        title: "Release-reviewer ran into an error during this turn.",
        ctx: { responseId: "resp_metadata_less" },
      },
    ]);
    expect(state.activeResponse?.state).toBe("failed");
  } finally {
    controller.abort();
  }
});

describe("chatStore — interaction_phase analytics", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];
  // Commit synchronously so each pushed frame lands without waiting a frame.
  const immediate: FrameScheduler = { schedule: (cb) => cb(), cancel: () => {} };

  type InteractionPhaseEvent = Extract<OmnigentAnalyticsEvent, { type: "interaction_phase" }>;
  let events: OmnigentAnalyticsEvent[];

  beforeEach(() => {
    // The projector is a module singleton; clear its in-flight tracking so an
    // un-terminated run from a prior case can't be swept (as "cancelled") here.
    resetInteractionTelemetryForTests();
    events = [];
    setOmnigentHostConfig({ analytics: (e) => events.push(e) });
  });
  afterEach(() => {
    // Drop the sink so no other suite's pump emits leak here. No fetcher is set
    // in this file, so the empty-config guard lets this reset through.
    setOmnigentHostConfig({});
  });

  const phases = (kind: OmnigentInteractionKind): InteractionPhaseEvent[] =>
    events.filter(
      (e): e is InteractionPhaseEvent =>
        e.type === "interaction_phase" && e.interactionKind === kind,
    );

  it("emits agent_run start on response.created and complete+duration on response.completed", async () => {
    useChatStore.setState({ conversationId: "conv_ip_run", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    void pumpStreamEvents("conv_ip_run", sink.stream, controller, setState, getState, immediate);

    sink.push(sse("response.created", { id: "resp_ip_run", status: "in_progress", output: [] }));
    await tick();
    sink.push(sse("response.completed", { id: "resp_ip_run", status: "completed", output: [] }));
    await tick();

    const runs = phases("agent_run");
    expect(runs).toHaveLength(2);
    expect(runs[0]).toEqual({
      type: "interaction_phase",
      interactionId: "resp_ip_run",
      interactionKind: "agent_run",
      phase: "start",
    });
    expect(runs[1]).toMatchObject({
      interactionId: "resp_ip_run",
      interactionKind: "agent_run",
      phase: "complete",
      status: "success",
    });
    expect(typeof runs[1]!.durationMs).toBe("number");

    controller.abort();
  });

  it("emits agent_run start only once for a re-delivered response.created", async () => {
    // SSE re-delivery on reconnect must not double-count a run: the id-keyed
    // start map guards the second `response.created`.
    useChatStore.setState({ conversationId: "conv_ip_dup", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    void pumpStreamEvents("conv_ip_dup", sink.stream, controller, setState, getState, immediate);

    sink.push(sse("response.created", { id: "resp_ip_dup", status: "in_progress", output: [] }));
    await tick();
    sink.push(sse("response.created", { id: "resp_ip_dup", status: "in_progress", output: [] }));
    await tick();

    const starts = phases("agent_run").filter((e) => e.phase === "start");
    expect(starts).toHaveLength(1);

    controller.abort();
  });

  it("maps run terminal status (completed→success, failed→failure, incomplete→cancelled)", async () => {
    async function runToTerminal(
      id: string,
      terminalType: string,
      terminalData: Record<string, unknown>,
    ): Promise<void> {
      useChatStore.setState({ conversationId: id, blocks: [] });
      const sink = pushableStream();
      const controller = new AbortController();
      void pumpStreamEvents(id, sink.stream, controller, setState, getState, immediate);
      sink.push(sse("response.created", { id, status: "in_progress", output: [] }));
      await tick();
      sink.push(sse(terminalType, { id, ...terminalData }));
      await tick();
      controller.abort();
    }

    await runToTerminal("resp_ip_ok", "response.completed", { status: "completed", output: [] });
    await runToTerminal("resp_ip_fail", "response.failed", { status: "failed", output: [] });
    await runToTerminal("resp_ip_inc", "response.incomplete", {
      status: "incomplete",
      output: [],
      reason: "max_iterations",
    });

    const completes = phases("agent_run").filter((e) => e.phase === "complete");
    expect(completes.map((e) => e.status)).toEqual(["success", "failure", "cancelled"]);
  });

  it("emits tool_call start (with name) and complete (with name + duration)", async () => {
    useChatStore.setState({ conversationId: "conv_ip_tool", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    void pumpStreamEvents("conv_ip_tool", sink.stream, controller, setState, getState, immediate);

    sink.push(sse("response.created", { id: "resp_ip_tool", status: "in_progress", output: [] }));
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "fc_ip_1",
          type: "function_call",
          response_id: "resp_ip_tool",
          call_id: "call_ip_1",
          name: "shell",
          arguments: "{}",
          status: "in_progress",
        },
      }),
    );
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "fco_ip_1",
          type: "function_call_output",
          response_id: "resp_ip_tool",
          call_id: "call_ip_1",
          status: "completed",
          output: "done",
        },
      }),
    );
    await tick();

    const tools = phases("tool_call");
    expect(tools).toHaveLength(2);
    expect(tools[0]).toEqual({
      type: "interaction_phase",
      interactionId: "call_ip_1",
      interactionKind: "tool_call",
      phase: "start",
      name: "shell",
    });
    expect(tools[1]).toMatchObject({
      interactionId: "call_ip_1",
      interactionKind: "tool_call",
      phase: "complete",
      name: "shell",
    });
    expect(typeof tools[1]!.durationMs).toBe("number");
    // No reliable success/failure signal on a tool result — the completion must
    // carry no status rather than a fabricated one.
    expect(tools[1]).not.toHaveProperty("status");

    controller.abort();
  });

  it("completes create_session on the first live activity, not on response.created alone", async () => {
    markSessionCreated("conv_ip_create", "computer");
    useChatStore.setState({ conversationId: "conv_ip_create", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    void pumpStreamEvents("conv_ip_create", sink.stream, controller, setState, getState, immediate);

    sink.push(sse("response.created", { id: "resp_ip_c", status: "in_progress", output: [] }));
    await tick();
    // The turn started but produced no assistant output yet — span stays open.
    expect(phases("create_session_computer").some((e) => e.phase === "complete")).toBe(false);

    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "fc_ip_c",
          type: "function_call",
          response_id: "resp_ip_c",
          call_id: "call_ip_c",
          name: "shell",
          arguments: "{}",
          status: "in_progress",
        },
      }),
    );
    await tick();

    const create = phases("create_session_computer");
    expect(create[0]).toMatchObject({ phase: "start" });
    expect(create.at(-1)).toMatchObject({ phase: "complete", status: "success" });

    controller.abort();
  });

  it("emits an approval complete with the mapped status for each verdict", async () => {
    useChatStore.setState({
      conversationId: "conv_ip_appr",
      blocks: [
        elicitationBlock("elic_ok"),
        elicitationBlock("elic_no"),
        elicitationBlock("elic_x"),
      ],
    });

    await useChatStore.getState().submitApproval("elic_ok", "accept");
    await useChatStore.getState().submitApproval("elic_no", "decline");
    await useChatStore.getState().submitApproval("elic_x", "cancel");

    expect(phases("approval")).toEqual([
      {
        type: "interaction_phase",
        interactionId: "elic_ok",
        interactionKind: "approval",
        phase: "complete",
        status: "success",
      },
      {
        type: "interaction_phase",
        interactionId: "elic_no",
        interactionKind: "approval",
        phase: "complete",
        status: "failure",
      },
      {
        type: "interaction_phase",
        interactionId: "elic_x",
        interactionKind: "approval",
        phase: "complete",
        status: "cancelled",
      },
    ]);
  });
});

describe("beginLocalConversation — optimistic model seed", () => {
  it("seeds the selected model + effort + harness + identity, not the previous model", () => {
    seedConversationsCache([]);
    // A previous session left a cross-session sticky pick; it must NOT leak into
    // the optimistic view — the seed is authoritative.
    useChatStore.setState({ sessionModelOverride: "claude-sonnet-4-6" });
    const begun = beginLocalConversation("hi", undefined, undefined, undefined, {
      modelOverride: "opus[1m]",
      reasoningEffort: "high",
      harness: "claude-sdk",
      boundAgentId: "agent_xyz",
      boundAgentName: "Debby",
    })!;
    expect(isTempConvId(begun.tempConvId)).toBe(true);
    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBe("opus[1m]");
    expect(state.sessionModelSeeded).toBe(true);
    expect(state.sessionReasoningEffort).toBe("high");
    expect(state.sessionHarness).toBe("claude-sdk");
    expect(state.boundAgentId).toBe("agent_xyz");
    expect(state.boundAgentName).toBe("Debby");
  });

  it("shows the resolved default model via llmModel when there is no override", () => {
    seedConversationsCache([]);
    const begun = beginLocalConversation("hi", undefined, undefined, undefined, {
      modelOverride: null,
      llmModel: "claude-opus-4-8",
      harness: "claude-sdk",
      boundAgentId: "agent_default",
      boundAgentName: "Polly",
    })!;
    expect(begun).not.toBeNull();
    const state = useChatStore.getState();
    // No override, but the resolved default is visible so the temp view reads
    // the real model rather than "agent default" / a stale pick.
    expect(state.sessionModelOverride).toBeNull();
    expect(state.llmModel).toBe("claude-opus-4-8");
    expect(state.sessionHarness).toBe("claude-sdk");
    expect(state.boundAgentName).toBe("Polly");
  });

  it("carries the routing flag + identity so the composer renders routing, not a model", () => {
    seedConversationsCache([]);
    const begun = beginLocalConversation("hi", undefined, undefined, undefined, {
      modelOverride: null,
      costControlModeOverride: "on",
      harness: "claude-sdk",
      boundAgentId: "agent_auto",
      boundAgentName: "Auto",
    })!;
    expect(begun).not.toBeNull();
    const state = useChatStore.getState();
    // routingOn === costControlModeOverride === "on" drives the routing label,
    // and the model stays unpinned — matching the normalized routing create.
    expect(state.costControlModeOverride).toBe("on");
    expect(state.sessionModelOverride).toBeNull();
    expect(state.sessionHarness).toBe("claude-sdk");
    expect(state.boundAgentId).toBe("agent_auto");
  });

  it("preserves the seeded model + identity across the temp→real rekey", () => {
    seedSession("conv_real");
    seedConversationsCache([]);
    const begun = beginLocalConversation("hi", undefined, undefined, undefined, {
      modelOverride: "opus[1m]",
      harness: "claude-sdk",
      boundAgentId: "agent_xyz",
      boundAgentName: "Debby",
    })!;
    hydrateLocalConversation(
      begun.tempConvId,
      "conv_real",
      "agent_xyz",
      "hi",
      undefined,
      begun.pendingMsgTempId,
      null,
      () => {},
    );
    // The registry rekey copies entry state, so the real entry carries the seed
    // until the server snapshot binds authoritative values.
    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBe("opus[1m]");
    expect(state.sessionHarness).toBe("claude-sdk");
    expect(state.boundAgentName).toBe("Debby");
    expect(state.sessionModelSeeded).toBe(true);
  });

  it("is backward compatible: a 4-arg call seeds no model fields", () => {
    seedConversationsCache([]);
    useChatStore.setState({ sessionModelOverride: "claude-sonnet-4-6" });
    beginLocalConversation("hi", undefined);
    const state = useChatStore.getState();
    expect(state.sessionModelOverride).toBeNull();
    expect(state.sessionHarness).toBeNull();
    expect(state.sessionModelSeeded).toBe(false);
  });

  it("seeds an explicit default effort into the optimistic conversation", () => {
    seedConversationsCache([]);
    useChatStore.setState({ sessionReasoningEffort: "high" });
    beginLocalConversation("hi", undefined, undefined, undefined, {
      modelOverride: null,
      reasoningEffort: null,
      harness: "claude-sdk",
    });
    const state = useChatStore.getState();
    expect(state.sessionReasoningEffort).toBeNull();
  });

  it("seeds an explicit effort into the optimistic conversation", () => {
    seedConversationsCache([]);
    beginLocalConversation("hi", undefined, undefined, undefined, {
      modelOverride: null,
      reasoningEffort: "low",
      harness: "claude-sdk",
    });
    const state = useChatStore.getState();
    expect(state.sessionReasoningEffort).toBe("low");
  });
});

describe("chatStore — one error card per failed turn", () => {
  const error = {
    code: "databricks_sign_in_pending",
    message: "Codex is waiting for a sign-in in this session's terminal.",
  };
  const errorBlocks = () => useChatStore.getState().blocks.filter((b) => b.type === "error");

  async function failOneTurn(): Promise<void> {
    seedSession("conv_one_card", []);
    await useChatStore.getState().switchTo("conv_one_card");
    // The stream reducer already rendered the harness's response.failed as an
    // error block for this response; the status edge arrives right after it.
    useChatStore.setState({
      blocks: [
        {
          type: "error",
          ctx: {
            agent: null,
            depth: 0,
            turn: 0,
            timestamp: 0,
            responseId: "resp_pending",
            itemId: "item_failed",
          },
          message: error.message,
          source: "harness",
          code: error.code,
        },
      ],
    });
    expect(errorBlocks()).toHaveLength(1);
  }

  it("does not add a second card when the failed status repeats the harness error", async () => {
    // The runner publishes the harness error's own code and message on the
    // failed status edge, so the edge is recognised as the same failure.
    await failOneTurn();
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_one_card",
      status: "failed",
      responseId: "resp_pending",
      error,
    });
    expect(errorBlocks()).toHaveLength(1);
  });

  it("adds a card when the failed status names a different failure", async () => {
    // A status edge whose code differs (the pre-fix generic host-setup code)
    // reads as a separate failure and renders a second card.
    await failOneTurn();
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_one_card",
      status: "failed",
      responseId: "resp_pending",
      error: { code: "runner_error", message: error.message },
    });
    expect(errorBlocks()).toHaveLength(2);
  });
});

describe("a send cut off by a reload", () => {
  beforeEach(() => {
    clearUnsentSends();
    vi.mocked(getCurrentUserId).mockReturnValue("user_a");
  });
  afterEach(() => {
    clearUnsentSends();
    vi.mocked(getCurrentUserId).mockReturnValue(null);
  });

  it("records the message while its POST is open and forgets it once answered", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    let answer: (() => void) | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return new Promise<Response>((resolve) => {
          answer = () => resolve(mockResponse({ queued: true, item_id: "ci_mock" }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const sending = useChatStore.getState().send("rerun the failing test", "agent_xyz");
    await vi.waitFor(() => expect(answer).toBeDefined());
    expect(peekUnsentSend("conv_existing")).toEqual({
      stableId: expect.any(String),
      text: "rerun the failing test",
      authorId: "user_a",
    });
    answer!();
    await sending;
    expect(peekUnsentSend("conv_existing")).toBeNull();
  });

  it("doesn't keep a side chat's send, which its composer can't take back", async () => {
    seedSession("conv_child");
    seedSession("conv_parent");
    await useChatStore.getState().switchTo("conv_child");
    await useChatStore.getState().switchTo("conv_parent");
    let answer: (() => void) | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_child/events")) {
        return new Promise<Response>((resolve) => {
          answer = () => resolve(mockResponse({ queued: true, item_id: "ci_mock" }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const sending = useChatStore.getState().send("rerun the failing test", "agent_xyz", undefined, {
      pinnedConversationId: "conv_child",
    });
    await vi.waitFor(() => expect(answer).toBeDefined());
    expect(peekUnsentSend("conv_child")).toBeNull();
    answer!();
    await sending;
  });

  it("doesn't keep a send made before identity resolves", async () => {
    // Its sender could never be checked against the next page's viewer.
    vi.mocked(getCurrentUserId).mockReturnValue(null);
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    let answer: (() => void) | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return new Promise<Response>((resolve) => {
          answer = () => resolve(mockResponse({ queued: true, item_id: "ci_mock" }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const sending = useChatStore.getState().send("rerun the failing test", "agent_xyz");
    await vi.waitFor(() => expect(answer).toBeDefined());
    expect(peekUnsentSend("conv_existing")).toBeNull();
    answer!();
    await sending;
  });

  it("forgets the record when the POST fails, handing the text back in memory", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("rerun the failing test", "agent_xyz");

    expect(peekUnsentSend("conv_existing")).toBeNull();
    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      conversationId: "conv_existing",
      text: "rerun the failing test",
    });
  });

  it("keeps the record when the page unloads mid-send", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    let abort: (() => void) | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return new Promise<Response>((_, reject) => {
          abort = () => reject(new TypeError("Failed to fetch"));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const sending = useChatStore.getState().send("rerun the failing test", "agent_xyz");
    await vi.waitFor(() => expect(abort).toBeDefined());
    // Unloading aborts the open POST, and the send still settles before the page goes.
    window.dispatchEvent(new Event("pagehide"));
    try {
      abort!();
      await sending;
      expect(peekUnsentSend("conv_existing")?.text).toBe("rerun the failing test");
    } finally {
      window.dispatchEvent(new Event("pageshow"));
    }
  });

  it("hands an unanswered send back to the composer on the next load", async () => {
    // The server held the POST for a sandbox wake and the tab reloaded meanwhile.
    seedSession("conv_reload", []);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toEqual({
      conversationId: "conv_reload",
      text: "rerun the failing test",
      files: [],
      stableId: "stable_reload",
      serverRefused: false,
      recovered: true,
    });
    expect(peekUnsentSend("conv_reload")).toBeNull();
  });

  it("keeps each queued message for the next load until it leaves the queue", async () => {
    seedSession("conv_queue", []);
    await useChatStore.getState().switchTo("conv_queue");
    useChatStore.setState({ sessionStatus: "running" });

    useChatStore.getState().enqueueMessage("run the linter next");
    useChatStore.getState().enqueueMessage("then the type checker");

    const [first, second] = useChatStore.getState().queuedMessages;
    expect(peekQueuedSends("conv_queue")).toEqual([
      { stableId: first!.stableId, text: "run the linter next", authorId: "user_a" },
      { stableId: second!.stableId, text: "then the type checker", authorId: "user_a" },
    ]);
    useChatStore.getState().dequeueMessage(first!.queueId);
    expect(peekQueuedSends("conv_queue").map((send) => send.text)).toEqual([
      "then the type checker",
    ]);
    // Signed out: the record follows the queue but takes no new text.
    vi.mocked(getCurrentUserId).mockReturnValue(null);
    useChatStore.getState().enqueueMessage("and the formatter");
    expect(peekQueuedSends("conv_queue")).toEqual([]);
  });

  it("doesn't keep a side chat's queue, which its composer can't take back", () => {
    bindConversationForTest("conv_main", { boundAgentId: "agent_main" });
    const side = conversationRegistry.acquire("conv_side");
    side.setState({ boundAgentId: "agent_side", sessionStatus: "running" });

    useChatStore.getState().enqueueMessage("side follow-up", undefined, undefined, "conv_side");

    expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    expect(peekQueuedSends("conv_side")).toEqual([]);
  });

  it("doesn't keep a side chat's send held for its offline host", async () => {
    seedSession("conv_child");
    seedSession("conv_parent");
    await useChatStore.getState().switchTo("conv_child");
    await useChatStore.getState().switchTo("conv_parent");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_child/events")) {
        return mockResponse(
          { error: { code: "host_offline", message: "The host is offline." } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("side follow-up", "agent_xyz", undefined, {
      pinnedConversationId: "conv_child",
    });

    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { conversationId: "conv_child", waitingForHost: true },
    ]);
    expect(peekQueuedSends("conv_child")).toEqual([]);
  });

  it("hands queued text back to the composer on the next load", async () => {
    seedSession("conv_reload", []);
    rememberQueuedSends("conv_reload", [
      { stableId: "stable_queued", text: "run the linter next", authorId: "user_a" },
    ]);

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toEqual({
      conversationId: "conv_reload",
      text: "run the linter next",
      files: [],
      stableId: "stable_queued",
      serverRefused: false,
      recovered: true,
    });
    expect(peekQueuedSends("conv_reload")).toEqual([]);
  });

  it("restores only the queued messages the snapshot doesn't hold", async () => {
    // The head's POST failed after the server persisted it, so it stayed queued for a retry.
    seedSession("conv_reload", [
      { ...userMessage("resp_reload", "rerun the failing test"), id: "stable_delivered" },
    ]);
    rememberQueuedSends("conv_reload", [
      { stableId: "stable_delivered", text: "rerun the failing test", authorId: "user_a" },
      { stableId: "stable_queued", text: "run the linter next", authorId: "user_a" },
    ]);

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "run the linter next",
      stableId: "stable_queued",
    });
  });

  it("joins an unanswered send and the queue behind it into one new message, keeping reply cards", async () => {
    seedSession("conv_reload", []);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });
    const reply: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "the lint step" }],
      text: "run the linter next",
    };
    rememberQueuedSends("conv_reload", [
      {
        stableId: "stable_queued",
        text: serializeReplyDraft(reply),
        replyDraft: reply,
        authorId: "user_a",
      },
    ]);

    await useChatStore.getState().switchTo("conv_reload");

    const restored = "rerun the failing test\n\n> the lint step\n\nrun the linter next";
    expect(useChatStore.getState().failedSendDraft).toEqual({
      conversationId: "conv_reload",
      text: restored,
      files: [],
      replyDraft: {
        version: 1,
        quotes: [{ before: "rerun the failing test", text: "the lint step" }],
        text: "run the linter next",
      },
      serverRefused: false,
      recovered: true,
    });
    expect(peekUnsentSend("conv_reload")).toBeNull();
    // Queued again while the agent works, the joined text is kept whole.
    useChatStore.setState({ sessionStatus: "running" });
    useChatStore.getState().enqueueMessage(restored);
    expect(peekQueuedSends("conv_reload").map((send) => send.text)).toEqual([restored]);
  });

  it("restores the queue once the unanswered send ahead of it proves delivered", async () => {
    seedSession("conv_reload", [
      { ...userMessage("resp_reload", "rerun the failing test"), id: "stable_reload" },
    ]);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });
    rememberQueuedSends("conv_reload", [
      { stableId: "stable_queued", text: "run the linter next", authorId: "user_a" },
    ]);

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "run the linter next",
      stableId: "stable_queued",
    });
    expect(peekUnsentSend("conv_reload")).toBeNull();
    expect(peekQueuedSends("conv_reload")).toEqual([]);
  });

  it("keeps an earlier page's queue while this page queues before restoring it", async () => {
    vi.mocked(getCurrentUserId).mockReturnValue(null);
    seedSession("conv_reload", []);
    rememberQueuedSends("conv_reload", [
      { stableId: "stable_queued", text: "run the linter next", authorId: "user_a" },
    ]);
    let identityChanged: (() => void) | undefined;
    vi.mocked(subscribeIdentity).mockImplementationOnce((listener) => {
      identityChanged = listener;
      return () => {};
    });
    await useChatStore.getState().switchTo("conv_reload");
    useChatStore.setState({ sessionStatus: "running" });

    useChatStore.getState().enqueueMessage("then the type checker");
    expect(peekQueuedSends("conv_reload").map((send) => send.text)).toEqual([
      "run the linter next",
    ]);
    vi.mocked(getCurrentUserId).mockReturnValue("user_a");
    identityChanged!();

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "run the linter next",
      stableId: "stable_queued",
    });
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "then the type checker",
    ]);
  });

  it("leaves messages this page still queues where they are", async () => {
    seedSession("conv_reload", []);
    useChatStore.setState({
      queuedMessages: [
        {
          queueId: "q_held",
          text: "run the linter next",
          conversationId: "conv_reload",
          stableId: "stable_held",
          requiresRetry: true,
        },
      ],
    });

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    expect(peekQueuedSends("conv_reload").map((send) => send.stableId)).toEqual(["stable_held"]);
  });

  it.each([
    { identified: true, remaining: "none" },
    { identified: false, remaining: "none" },
    { identified: true, remaining: "unsent" },
    { identified: false, remaining: "unsent" },
    { identified: true, remaining: "queued" },
    { identified: false, remaining: "queued" },
    { identified: false, remaining: "none", delivery: "event" },
    { identified: false, remaining: "none", delivery: "history" },
  ])(
    "filters delivered shells before reload restoration ($identified, $remaining)",
    async ({ identified, remaining, ...timing }) => {
      const delivery = "delivery" in timing ? timing.delivery : "snapshot";
      const stableId = "a".repeat(32);
      const unresolvedId = "b".repeat(32);
      const shell: ConversationItem = {
        id: "terminal_mirror",
        response_id: "resp_shell",
        type: "terminal_command",
        status: "completed",
        kind: "input",
        input: "echo hello",
        submission: { pending_id: "pending_shell", stable_id: stableId },
      };
      seedSession("conv_reload", delivery === "snapshot" ? [shell] : []);
      rememberUnsentSend("conv_reload", { stableId, text: "!echo hello", authorId: "user_a" });
      const unresolved = { stableId: unresolvedId, text: "still unsent", authorId: "user_a" };
      if (remaining === "unsent") rememberUnsentSend("conv_reload", unresolved);
      if (remaining === "queued") rememberQueuedSends("conv_reload", [unresolved]);
      let identityChanged: (() => void) | undefined;
      if (!identified) {
        vi.mocked(getCurrentUserId).mockReturnValue(null);
        vi.mocked(subscribeIdentity).mockImplementationOnce((listener) => {
          identityChanged = listener;
          return () => {};
        });
      }
      await useChatStore.getState().switchTo("conv_reload");
      if (!identified) {
        expect(useChatStore.getState().failedSendDraft).toBeNull();
        if (delivery === "event") {
          handleSessionEvent({
            type: "terminal_command",
            kind: "input",
            itemId: "terminal_mirror",
            responseId: "resp_shell",
            input: "echo hello",
            stdout: null,
            stderr: null,
            submission: { pendingId: "pending_shell", stableId },
          });
        } else if (delivery === "history") {
          useChatStore.setState({ blocks: itemsToBlocks([shell]) });
        }
        vi.mocked(getCurrentUserId).mockReturnValue("user_a");
        identityChanged!();
      }
      if (remaining === "none") expect(useChatStore.getState().failedSendDraft).toBeNull();
      else
        expect(useChatStore.getState().failedSendDraft).toMatchObject({
          text: "still unsent",
          stableId: unresolvedId,
        });
      expect(peekUnsentSends("conv_reload")).toEqual([]);
      expect(peekQueuedSends("conv_reload")).toEqual([]);
    },
  );

  it("drops a send the snapshot shows persisted", async () => {
    seedSession("conv_reload", [
      { ...userMessage("resp_reload", "rerun the failing test"), id: "stable_reload" },
    ]);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(peekUnsentSend("conv_reload")).toBeNull();
  });

  it("restores a send even when pending_inputs holds the same text", async () => {
    // Pending entries carry no stable id, so an identical queued message is no proof.
    seedSession("conv_reload", []);
    seedPendingInputs("conv_reload", [
      {
        pending_id: "pending_reload",
        content: [{ type: "input_text", text: "rerun the failing test" }],
      },
    ]);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "rerun the failing test",
      stableId: "stable_reload",
    });
  });

  it("keeps another account from recovering a send", async () => {
    seedSession("conv_reload", []);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });
    vi.mocked(getCurrentUserId).mockReturnValue("user_b");

    await useChatStore.getState().switchTo("conv_reload");

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(peekUnsentSend("conv_reload")).toBeNull();
  });

  it("restores a send once identity resolves", async () => {
    vi.mocked(getCurrentUserId).mockReturnValue(null);
    seedSession("conv_reload", []);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });
    let identityChanged: (() => void) | undefined;
    vi.mocked(subscribeIdentity).mockImplementationOnce((listener) => {
      identityChanged = listener;
      return () => {};
    });

    await useChatStore.getState().switchTo("conv_reload");

    // No sender to check against yet, so the record waits.
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(peekUnsentSend("conv_reload")?.text).toBe("rerun the failing test");
    // A probe that fails in transit leaves identity unresolved.
    identityChanged!();
    expect(useChatStore.getState().failedSendDraft).toBeNull();

    vi.mocked(getCurrentUserId).mockReturnValue("user_a");
    identityChanged!();

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      conversationId: "conv_reload",
      text: "rerun the failing test",
      stableId: "stable_reload",
    });
    expect(peekUnsentSend("conv_reload")).toBeNull();
  });

  it("drops a waiting send once identity names another account", async () => {
    vi.mocked(getCurrentUserId).mockReturnValue(null);
    seedSession("conv_reload", []);
    rememberUnsentSend("conv_reload", {
      stableId: "stable_reload",
      text: "rerun the failing test",
      authorId: "user_a",
    });
    let identityChanged: (() => void) | undefined;
    vi.mocked(subscribeIdentity).mockImplementationOnce((listener) => {
      identityChanged = listener;
      return () => {};
    });

    await useChatStore.getState().switchTo("conv_reload");
    vi.mocked(getCurrentUserId).mockReturnValue("user_b");
    identityChanged!();

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(peekUnsentSend("conv_reload")).toBeNull();
  });
});

it.each(["restore", "newer", "foreign", "delivered", "no-id", "refused", "unsettled"])(
  "consumes failed drafts safely: %s",
  (scenario) => {
    const id = "failed-draft-owner";
    const failed = {
      conversationId: scenario === "foreign" ? "other" : id,
      text: "Retry",
      files: [],
      stableId: scenario === "no-id" ? undefined : "stable",
      serverRefused: scenario === "refused",
      unsettled: scenario === "unsettled",
    };
    const entry = conversationRegistry.acquire(id);
    entry.setState({
      failedSendDraft: failed,
      blocks: ["delivered", "refused", "unsettled"].includes(scenario)
        ? itemsToBlocks([
            {
              id: "stable",
              response_id: "turn",
              type: "message",
              role: "user",
              status: "completed",
              content: [{ type: "input_text", text: "Retry" }],
            },
          ])
        : [],
    });
    const restore = !["foreign", "delivered", "newer"].includes(scenario);
    expect(takeFailedSendDraft(id, scenario === "newer")).toBe(restore ? failed : null);
    expect(entry.getState().failedSendDraft).toBe(scenario === "foreign" ? failed : null);
    expect(entry.getState().pendingRetryStableId).toBe(restore ? (failed.stableId ?? null) : null);
    const restored = entry.getState().restoredSendDraft;
    expect(restored !== null).toBe(restore && scenario !== "no-id");
    if (restored) {
      expect(restoredSendDraftUnchanged(restored, "stable", "Retry", [], undefined)).toBe(true);
      expect(restoredSendDraftUnchanged(restored, "stable", "Edited", [], undefined)).toBe(false);
    }
    if (scenario !== "foreign") expect(takeFailedSendDraft(id, false)).toBeNull();
  },
);

describe("chatStore — sidebar holds for submitted verdicts", () => {
  it("holds the answer while the POST is in flight and keeps it once acknowledged", async () => {
    bindConversationForTest("conv_hold");
    observeSessionPendingCounts([{ id: "conv_hold", pending_elicitations_count: 1 }]);
    useChatStore.setState({ blocks: [elicitationBlock("elic_hold")] });
    let finish!: (response: Response) => void;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );

    const submitting = useChatStore.getState().submitApproval("elic_hold", "accept");

    expect(getLocalElicitationResolutions().answeredElicitationIds.has("elic_hold")).toBe(true);
    expect(getLocalElicitationResolutions().heldBySession.get("conv_hold")?.answers).toBe(1);

    finish(mockResponse({ queued: false }, { ok: true, status: 202 }));
    await submitting;

    expect(getLocalElicitationResolutions().answeredElicitationIds.has("elic_hold")).toBe(true);
  });

  it.each([
    ["succeeds", { ok: true, status: 202 }],
    ["fails", { ok: false, status: 500 }],
  ] as const)("keeps a retry's hold when the earlier POST %s", async (_outcome, init) => {
    vi.useFakeTimers();
    bindConversationForTest("conv_hold_retry");
    useChatStore.setState({ blocks: [elicitationBlock("elic_retry")] });
    const finishes: ((response: Response) => void)[] = [];
    const deferred = () =>
      new Promise<Response>((resolve) => {
        finishes.push(resolve);
      });
    fetchMock.mockImplementationOnce(deferred).mockImplementationOnce(deferred);

    const earlier = useChatStore.getState().submitApproval("elic_retry", "accept");
    const retry = useChatStore.getState().submitApproval("elic_retry", "accept");
    finishes[0]?.(mockResponse({ queued: false }, init));
    await earlier;
    vi.advanceTimersByTime(SUBMIT_TIMEOUT_MS - 1);
    expect(getLocalElicitationResolutions().answeredElicitationIds.has("elic_retry")).toBe(true);
    vi.advanceTimersByTime(1);
    expect(getLocalElicitationResolutions().answeredElicitationIds.has("elic_retry")).toBe(false);

    finishes[1]?.(mockResponse({ queued: false }, { ok: true, status: 202 }));
    await retry;
  });
});
