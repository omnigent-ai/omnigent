// The Main session's page: it opens the caller's Main session, or, before they have one, sets
// it up. Its host, agent and model start from Main's defaults or what it last started with.
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { HouseIcon, Loader2Icon } from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import {
  SessionStartFields,
  useSessionStart,
  type SessionStartDefaults,
} from "@/components/sessionStart/SessionStartFields";
import { Button } from "@/components/ui/button";
import { archiveConversation } from "@/hooks/useConversations";
import { MainSessionError, useChooseMainSession, useMainSession } from "@/hooks/useMainSession";
import { useNavigate } from "@/lib/routing";

/** Remembers what Main last started with, apart from other start forms. */
const MAIN_SESSION_SCOPE = "main-session";

/** Main starts as native Claude Code on Opus until its setup is changed. */
export const MAIN_SESSION_DEFAULTS: SessionStartDefaults = {
  agentName: "claude-native-ui",
  settings: { modelOverride: "opus" },
};

export const MAIN_SESSION_TITLE = "Main";

function MainSessionSetup() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const start = useSessionStart(MAIN_SESSION_SCOPE, MAIN_SESSION_DEFAULTS);
  const choose = useChooseMainSession();
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const startMain = async () => {
    setStarting(true);
    setError(null);
    try {
      const { session } = await start.create({
        text: "",
        title: MAIN_SESSION_TITLE,
        sendsTextOnOpen: false,
      });
      try {
        await choose.mutateAsync(session.id);
      } catch (refused) {
        // Another tab made one first: this session isn't needed, and the page opens that one.
        if (refused instanceof MainSessionError && refused.status === 409) {
          void archiveConversation(session.id, true)
            .catch(() => undefined)
            .finally(() => void queryClient.invalidateQueries({ queryKey: ["conversations"] }));
          return;
        }
        throw refused;
      }
      navigate(`/c/${encodeURIComponent(session.id)}`);
    } catch (failed) {
      setError(failed instanceof Error ? failed.message : String(failed));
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
      <SessionStartFields
        start={start}
        componentIdPrefix="main_session.setup"
        testIdPrefix="main-session"
        agentUnavailableText="The agent Main last started with is no longer available. Choose another agent."
      />
      {error !== null && (
        <p className="text-sm text-destructive" role="alert" data-testid="main-session-error">
          {error}
        </p>
      )}
      <div className="flex justify-end">
        <Button
          type="button"
          onClick={() => void startMain()}
          disabled={!start.ready || starting}
          data-testid="main-session-start"
        >
          {starting && <Loader2Icon className="size-4 animate-spin" aria-hidden />}
          Start
        </Button>
      </div>
    </div>
  );
}

export function MainSessionPage() {
  const navigate = useNavigate();
  const { available, state, query } = useMainSession();
  const sessionId = state?.session_id ?? null;

  useEffect(() => {
    if (sessionId !== null) navigate(`/c/${encodeURIComponent(sessionId)}`, { replace: true });
  }, [navigate, sessionId]);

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
  } else if (state === undefined || sessionId !== null) {
    content = <Loader2Icon className="size-5 animate-spin text-muted-foreground" aria-hidden />;
  } else {
    content = <MainSessionSetup />;
  }
  return (
    <PageScroll>
      <div className="mx-auto w-full max-w-2xl px-4 py-8">{content}</div>
    </PageScroll>
  );
}
