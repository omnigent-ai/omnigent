import { useEffect, useState } from "react";
import {
  getCachedServerInfo,
  initialServerInfo,
  reducedUiPollingEnabled,
} from "@/lib/capabilities";

/** Wait for the existing boot probe before choosing the session polling policy. */
export function useReducedUiPolling(): boolean | undefined {
  const [ready, setReady] = useState(() => getCachedServerInfo() !== null);
  useEffect(() => {
    if (ready) return;
    let cancelled = false;
    void initialServerInfo.then(() => {
      if (!cancelled) setReady(true);
    });
    return () => {
      cancelled = true;
    };
  }, [ready]);
  return ready ? reducedUiPollingEnabled() : undefined;
}
