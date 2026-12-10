import { useSyncExternalStore } from "react";
import {
  getCachedServerInfo,
  reducedUiPollingEnabled,
  subscribeServerInfo,
} from "@/lib/capabilities";

/** Follow the shared polling policy, waiting for the existing boot probe initially. */
export function useReducedUiPolling(): boolean | undefined {
  const info = useSyncExternalStore(subscribeServerInfo, getCachedServerInfo, () => null);
  return info === null ? undefined : reducedUiPollingEnabled();
}
