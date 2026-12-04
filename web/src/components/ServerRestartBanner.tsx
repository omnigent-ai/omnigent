import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { authenticatedFetch } from "@/lib/identity";
import {
  isServerRestartError,
  SERVER_RESTART_EVENT,
  SERVER_RESTART_MESSAGE,
} from "@/lib/serverRestart";

/** How often to check whether a restarting server is back. */
const RESTART_POLL_MS = 2_000;
/** How long one check may take before it counts as not back. */
const HEALTH_CHECK_TIMEOUT_MS = 5_000;
/** Failed requests in a row, with no answer between, before the banner shows. */
export const RESTART_FAILURES_TO_SHOW = 3;

async function serverIsBack(): Promise<boolean> {
  try {
    // A check that stalls counts as not back, so the next one can run.
    const response = await authenticatedFetch("/health", {
      cache: "no-store",
      signal: AbortSignal.timeout(HEALTH_CHECK_TIMEOUT_MS),
    });
    return response.ok;
  } catch {
    return false;
  }
}

/**
 * While the server is restarting, says so above the app. It waits for the server
 * to answer again, then refreshes the app's data and clears itself, with no reload.
 */
export function ServerRestartBanner() {
  const queryClient = useQueryClient();
  const [restarting, setRestarting] = useState(false);

  useEffect(() => {
    // One slow or dropped request on a busy server isn't a restart; a run of them is.
    let failuresInARow = 0;
    const onRestart = () => {
      failuresInARow += 1;
      if (failuresInARow >= RESTART_FAILURES_TO_SHOW) setRestarting(true);
    };
    const onAnswer = () => {
      failuresInARow = 0;
    };
    window.addEventListener(SERVER_RESTART_EVENT, onRestart);
    const unsubscribeQueries = queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated") return;
      if (event.action.type === "error" && isServerRestartError(event.action.error)) onRestart();
      if (event.action.type === "success" && !event.action.manual) onAnswer();
    });
    const unsubscribeMutations = queryClient.getMutationCache().subscribe((event) => {
      if (event.type !== "updated") return;
      if (event.action.type === "error" && isServerRestartError(event.action.error)) onRestart();
      if (event.action.type === "success") onAnswer();
    });
    return () => {
      window.removeEventListener(SERVER_RESTART_EVENT, onRestart);
      unsubscribeQueries();
      unsubscribeMutations();
    };
  }, [queryClient]);

  useEffect(() => {
    if (!restarting) return;
    let cancelled = false;
    let checking = false;
    const timer = window.setInterval(() => {
      // One check at a time: a slow answer is waited for, not stacked behind.
      if (checking) return;
      checking = true;
      void serverIsBack().then((back) => {
        checking = false;
        if (!back || cancelled) return;
        cancelled = true;
        window.clearInterval(timer);
        setRestarting(false);
        void queryClient.invalidateQueries();
      });
    }, RESTART_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [restarting, queryClient]);

  if (!restarting) return null;
  return (
    <div
      role="status"
      data-testid="server-restart-banner"
      className="fixed top-3 left-1/2 z-50 flex -translate-x-1/2 items-center gap-2 rounded-full border border-border bg-background px-4 py-2 text-sm shadow-md"
    >
      <Spinner aria-hidden className="size-3.5" />
      {SERVER_RESTART_MESSAGE}
    </div>
  );
}
