// The Main session's page: it opens the caller's Main session, or, before they have one, sets
// it up. Its host, agent and model start from Main's defaults or what it last started with.
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { HouseIcon, Loader2Icon } from "lucide-react";
import { toast } from "sonner";

import { PageScroll } from "@/components/PageScroll";
import {
  SessionStartFields,
  useSessionStart,
  type SessionStart,
  type SessionStartDefaults,
} from "@/components/sessionStart/SessionStartFields";
import { Button } from "@/components/ui/button";
import { archiveConversation } from "@/hooks/useConversations";
import { useHostModelOptions } from "@/hooks/useHosts";
import {
  MainSessionError,
  isMainSessionUnsupported,
  useChooseMainSession,
  useMainSession,
} from "@/hooks/useMainSession";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { useNavigate } from "@/lib/routing";

/** Remembers what Main last started with, apart from other start forms. */
const MAIN_SESSION_SCOPE = "main-session";

/** Main starts as native Claude Code on Opus until its setup is changed. */
export const MAIN_SESSION_DEFAULTS: SessionStartDefaults = {
  agentName: "claude-native-ui",
  settings: { modelOverride: "opus" },
};

export const MAIN_SESSION_TITLE = "Main";

/**
 * Whether the agent's model list is still loading. The model picker settles on Main's model only
 * once the list confirms the host offers it, so starting before then would use the host default.
 */
function useModelsPending(start: SessionStart): boolean {
  const { agent } = start;
  const harness = agent
    ? (nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness ?? null)
    : null;
  const fromHost = harness !== null && !start.sandboxSelected && start.hostOnline;
  const hostModels = useHostModelOptions(
    fromHost ? start.hostId : null,
    harness ?? "claude-native",
    fromHost,
    { poll: false },
  );
  if (start.sandboxSelected) return start.sandboxModels.isLoading;
  return fromHost && hostModels.isPending;
}

function MainSessionSetup({
  created,
  setCreated,
}: {
  /** A session made by a Start whose naming failed: trying again names it, not a new one. */
  created: string | null;
  setCreated: (sessionId: string | null) => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const start = useSessionStart(MAIN_SESSION_SCOPE, MAIN_SESSION_DEFAULTS);
  const modelsPending = useModelsPending(start);
  const choose = useChooseMainSession();
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const startMain = async () => {
    setStarting(true);
    setError(null);
    try {
      const sessionId =
        created ??
        (await start.create({ text: "", title: MAIN_SESSION_TITLE, sendsTextOnOpen: false }))
          .session.id;
      setCreated(sessionId);
      try {
        await choose.mutateAsync(sessionId);
      } catch (refused) {
        if (!(refused instanceof MainSessionError) || refused.status !== 409) throw refused;
        // Another tab made one first. This one isn't needed; the page opens that one once the
        // refreshed Main state arrives.
        setCreated(null);
        // The page leaves for the other one, so a failed cleanup is reported where it stays seen.
        try {
          await archiveConversation(sessionId, true);
        } catch {
          toast.error(
            "Another tab already made your Main session. Archive the extra “Main” session in your session list.",
          );
        }
        void queryClient.invalidateQueries({ queryKey: ["conversations"] });
        return;
      }
      setCreated(null);
      navigate(`/c/${encodeURIComponent(sessionId)}`);
    } catch (failed) {
      setError(
        isMainSessionUnsupported(failed)
          ? "The session started, but the server couldn’t make it your Main session. Try again."
          : failed instanceof Error
            ? failed.message
            : String(failed),
      );
    } finally {
      setStarting(false);
    }
  };

  return (
    <div className="flex flex-col gap-5" data-testid="main-session-setup">
      <div className="flex flex-col gap-1">
        <h1 className="flex items-center gap-2 text-lg font-semibold">
          <HouseIcon className="size-5" aria-hidden />
          {MAIN_SESSION_TITLE}
        </h1>
        <p className="text-sm text-muted-foreground">
          Your Main session is the one you come back to: ask it anything, and it hands longer work
          to other sessions. You have one; archive it to start over.
        </p>
      </div>
      {/* A started session keeps the choices it was made with. */}
      <fieldset disabled={starting || created !== null} className="flex min-w-0 flex-col gap-5">
        <SessionStartFields
          start={start}
          componentIdPrefix="main_session.setup"
          testIdPrefix="main-session"
          agentUnavailableText="The agent Main last started with is no longer available. Choose another agent."
        />
      </fieldset>
      {error !== null && (
        <p className="text-sm text-destructive" role="alert" data-testid="main-session-error">
          {error}
        </p>
      )}
      <div className="flex justify-end">
        <Button
          type="button"
          onClick={() => void startMain()}
          disabled={starting || (created === null && (!start.ready || modelsPending))}
          data-testid="main-session-start"
        >
          {starting && <Loader2Icon className="size-4 animate-spin" aria-hidden />}
          {created === null ? "Start" : "Try again"}
        </Button>
      </div>
    </div>
  );
}

export function MainSessionPage() {
  const navigate = useNavigate();
  // A cached Main session may since have been archived; open it only once a read on this visit
  // succeeds, not on cached data a failed read left behind.
  const { available, state, query } = useMainSession({ fresh: true });
  const settled = query.isFetchedAfterMount && query.isSuccess;
  const sessionId = settled ? (state?.session_id ?? null) : null;
  // Kept here, not in the setup, which an error screen can replace while a read is failing.
  const [created, setCreated] = useState<string | null>(null);

  useEffect(() => {
    if (sessionId === null) return;
    // Another session became Main meanwhile: the one this page started isn't needed.
    if (created !== null && created !== sessionId) {
      void archiveConversation(created, true).catch(() =>
        toast.error("Archive the extra “Main” session in your session list."),
      );
    }
    navigate(`/c/${encodeURIComponent(sessionId)}`, { replace: true });
  }, [created, navigate, sessionId]);

  let content;
  if (!available) {
    content = (
      <p className="text-sm text-muted-foreground" data-testid="main-session-unavailable">
        This server doesn’t offer a Main session.
      </p>
    );
  } else if (query.isError) {
    content = (
      <p className="text-sm text-destructive" role="alert">
        Couldn’t load your Main session: {query.error.message}
      </p>
    );
  } else if (!settled || sessionId !== null) {
    content = <Loader2Icon className="size-5 animate-spin text-muted-foreground" aria-hidden />;
  } else {
    content = <MainSessionSetup created={created} setCreated={setCreated} />;
  }
  return (
    <PageScroll>
      <div className="mx-auto w-full max-w-2xl px-4 py-8">{content}</div>
    </PageScroll>
  );
}
