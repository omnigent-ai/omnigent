// The Main session's page: it opens the caller's Main session, or, before they have one, sets
// it up. Its host, agent and model start as New session's do.
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";
import { toast } from "sonner";

import starfish from "@/assets/omnigent-starfish-icon.png";
import { PageScroll } from "@/components/PageScroll";
import { SessionStartFields, useSessionStart } from "@/components/sessionStart/SessionStartFields";
import { Button } from "@/components/ui/button";
import { archiveConversation } from "@/hooks/useConversations";
import {
  MainSessionError,
  isMainSessionUnsupported,
  useChooseMainSession,
  useMainSessionVisit,
} from "@/hooks/useMainSession";
import { randomUUID } from "@/lib/randomUUID";
import { useLocation, useNavigate } from "@/lib/routing";
import { MainSessionConversationPreview, MainSessionExplainers } from "@/pages/MainSessionIntro";

/** Remembers what Main last started with, apart from other start forms. */
const MAIN_SESSION_SCOPE = "main-session";

export const MAIN_SESSION_TITLE = "Main";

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
  const start = useSessionStart(MAIN_SESSION_SCOPE);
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
      // Back from the new session skips this page, which would only open it again.
      navigate(`/c/${encodeURIComponent(sessionId)}`, { replace: true });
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
    <div className="flex flex-col gap-10" data-testid="main-session-setup">
      <div className="grid items-start gap-8 lg:grid-cols-[minmax(0,1fr)_20rem]">
        <div className="flex flex-col gap-5">
          <div className="flex flex-col gap-2">
            <span className="text-xs font-semibold tracking-wider text-muted-foreground uppercase">
              Main session
            </span>
            <h1 className="flex items-center gap-2.5 text-3xl font-semibold tracking-tight">
              Your coordinator
              <img src={starfish} alt="" className="size-10 -translate-y-0.5 -rotate-6" />
            </h1>
            <p className="text-base text-muted-foreground">
              For everything you’re working on: ask what’s going on, hand it new work, and check in
              on your other sessions from one place.
            </p>
          </div>
          <MainSessionConversationPreview />
        </div>
        <div className="flex flex-col gap-4 rounded-xl border border-border bg-card p-5">
          <h2 className="text-sm font-semibold">Set up Main</h2>
          {/* A started session keeps the choices it was made with. */}
          <fieldset disabled={starting || created !== null} className="flex min-w-0 flex-col gap-4">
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
          <Button
            type="button"
            onClick={() => void startMain()}
            disabled={starting || (created === null && !start.ready)}
            data-testid="main-session-start"
            className="w-full bg-brand-accent text-white hover:bg-brand-accent/90"
          >
            {starting && <Loader2Icon className="size-4 animate-spin" aria-hidden />}
            {created === null ? "Start Main" : "Try again"}
          </Button>
          <p className="text-xs text-muted-foreground">
            You have one Main session. Archive it any time to start over.
          </p>
        </div>
      </div>
      <MainSessionExplainers />
    </div>
  );
}

export function MainSessionPage() {
  const navigate = useNavigate();
  // A cached Main session may since have been archived, or one made elsewhere: open it only once
  // a read of this visit's own succeeds. Each navigation, even to this same page (the logo while
  // setup shows), is a new visit that reads again without remounting the page.
  const { key: navigationKey } = useLocation();
  // A router's first location always has the same key, so a remount adds its own id.
  const [mountId] = useState(randomUUID);
  const { available, state, query } = useMainSessionVisit(`${mountId}:${navigationKey}`);
  const settled = query.isSuccess;
  const sessionId = settled ? (state?.session_id ?? null) : null;
  // Kept here, not in the setup, which an error screen can replace while a read is failing.
  const [created, setCreated] = useState<string | null>(null);

  // An older server answered this visit's read: open New session, as the logo would there,
  // unless this page started a session that Try again still has to name.
  const unsupported = isMainSessionUnsupported(query.error);
  useEffect(() => {
    if (unsupported && created === null) navigate("/", { replace: true });
  }, [created, navigate, unsupported]);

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
  if (created !== null && sessionId === null) {
    // A started session still has to be named: Try again stays, whatever the reads say.
    content = <MainSessionSetup created={created} setCreated={setCreated} />;
  } else if (!available) {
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
    <PageScroll maxWidthClassName="max-w-5xl">
      <div className="w-full px-4 py-8">{content}</div>
    </PageScroll>
  );
}
