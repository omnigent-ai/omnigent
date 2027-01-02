import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { authenticatedFetch } from "@/lib/identity";
import { isIOSShell } from "@/lib/nativeBridge";
import { queryRetryDelay } from "@/lib/queryRetry";
import {
  SERVER_ANSWER_EVENT,
  SERVER_RESTART_EVENT,
  SERVER_RESTART_MESSAGE,
} from "@/lib/serverRestart";
import { cn } from "@/lib/utils";

/** Show sustained restart failures, then refresh the app when the server returns. */
export function ServerRestartBanner() {
  const queryClient = useQueryClient();
  const [restartGeneration, setRestartGeneration] = useState<number | null>(null);
  const failureGeneration = useRef(0);

  useEffect(() => {
    let failuresInARow = 0;
    const onRestart = () => {
      const generation = ++failureGeneration.current;
      // React can batch recovery with three failed refetches. Give the new outage
      // its own polling effect without resetting backoff during an active outage.
      if (++failuresInARow === 3) setRestartGeneration((active) => active ?? generation);
    };
    const onAnswer = () => {
      failuresInARow = 0;
    };
    window.addEventListener(SERVER_RESTART_EVENT, onRestart);
    window.addEventListener(SERVER_ANSWER_EVENT, onAnswer);
    return () => {
      window.removeEventListener(SERVER_RESTART_EVENT, onRestart);
      window.removeEventListener(SERVER_ANSWER_EVENT, onAnswer);
    };
  }, []);

  useEffect(() => {
    if (restartGeneration === null) return;
    let cancelled = false;
    let attempts = 1;
    let timer: ReturnType<typeof setTimeout>;
    let controller: AbortController | undefined;
    const schedule = () => {
      timer = setTimeout(() => void check(), queryRetryDelay(attempts, null));
    };
    const check = async () => {
      const generation = failureGeneration.current;
      const probeController = new AbortController();
      controller = probeController;
      let timeout: ReturnType<typeof setTimeout> | undefined;
      const deadline = new Promise<false>((resolve) => {
        timeout = setTimeout(() => {
          resolve(false);
          probeController.abort();
        }, 5_000);
      });
      let back = false;
      try {
        const probe = async () => {
          // No session parameters: this existing liveness check does no database reads.
          const response = await authenticatedFetch("/health", { signal: probeController.signal });
          if (probeController.signal.aborted) return false;
          await response.body?.cancel();
          return response.ok;
        };
        // Host fetchers and body cancellation need not settle when aborted.
        back = await Promise.race([probe(), deadline]);
      } catch {
        // A dropped or stalled probe waits for the next backoff interval.
      } finally {
        clearTimeout(timeout);
      }
      if (cancelled) return;
      if (back && generation === failureGeneration.current) {
        setRestartGeneration(null);
        // Reads that succeeded or recovered on their own need no extra request.
        void queryClient.invalidateQueries({
          predicate: (query) => query.state.status === "error" || query.state.fetchFailureCount > 0,
        });
      } else {
        attempts += 1;
        schedule();
      }
    };
    schedule();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      controller?.abort();
    };
  }, [restartGeneration, queryClient]);

  if (restartGeneration === null) return null;
  return (
    <div
      role="status"
      className={cn(
        "pointer-events-none fixed left-1/2 z-50 flex -translate-x-1/2 items-center gap-2 rounded-full border border-border bg-background px-4 py-2 text-sm shadow-md",
        isIOSShell()
          ? "top-[calc(var(--omnigent-inset-top,0px)+var(--omnigent-header-height,3.5rem))]"
          : "top-3",
      )}
    >
      <Spinner aria-hidden className="size-3.5" />
      {SERVER_RESTART_MESSAGE}
    </div>
  );
}
