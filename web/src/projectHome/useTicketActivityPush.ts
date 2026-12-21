import { useCallback, useEffect, useLayoutEffect, useState, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { factoryKeys } from "@/lib/factoryApi";
import { factorySettingsSocket, factoryUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  showFactoryProject,
  watchProjectSettings,
  watchTicketActivity,
} from "@/lib/ticketActivityUpdates";

const subscribeSettingsStatus = (listener: () => void) =>
  factorySettingsSocket.subscribeStatus(listener);

/** Set the board route before its ticket effects subscribe. */
export function useFactoryUpdatesProject(projectId: string | null) {
  const info = useServerInfo();
  const enabled = info !== "loading" && info.factory_project_updates === true;
  useLayoutEffect(() => {
    if (!enabled || !projectId) return;
    return showFactoryProject(projectId);
  }, [enabled, projectId]);
}

interface PushState {
  key: string;
  position: number | null;
  live: boolean;
  removed: boolean;
}

/** A socket is healthy for a ticket only after that ticket's watch is acknowledged. */
export function useTicketActivityPush(projectId: string, ticketId: string, enabled: boolean) {
  const client = useQueryClient();
  const key = `${projectId}:${ticketId}`;
  const [state, setState] = useState<PushState>({
    key,
    position: null,
    live: false,
    removed: false,
  });
  useEffect(() => {
    setState({ key: `${projectId}:${ticketId}`, position: null, live: false, removed: false });
    if (!enabled) return;
    const stopStatus = factoryUpdatesSocket.subscribeStatus(() => {
      if (!factoryUpdatesSocket.isConnected()) setState((current) => ({ ...current, live: false }));
    });
    const stopWatch = watchTicketActivity(
      { project_id: projectId, ticket_id: ticketId },
      (frame) => {
        if (frame.type === "snapshot" || frame.type === "ticket_subscriptions_reset") {
          setState((current) => ({ ...current, live: false }));
        } else if (
          (frame.type === "ticket_activity" || frame.type === "ticket_removed") &&
          frame.project_id === projectId &&
          frame.ticket_id === ticketId
        ) {
          if (frame.type === "ticket_removed") {
            // Activity can be mounted without the ticket panel.
            client.removeQueries({ queryKey: factoryKeys.ticket(projectId, ticketId) });
            setState((current) => ({ ...current, live: false, removed: true }));
          } else if (Number.isSafeInteger(frame.position) && frame.position >= 0) {
            setState((current) => ({
              ...current,
              position: Math.max(current.position ?? -1, frame.position),
              live: true,
              removed: false,
            }));
          }
        }
      },
    );
    return () => {
      stopWatch();
      stopStatus();
    };
  }, [projectId, ticketId, enabled, client]);
  return state.key === key ? state : { key, position: null, live: false, removed: false };
}

/**
 * An owner's displayed board keeps its settings connection open, and re-reads the
 * project's settings when the server pushes a change or acknowledges a reconnect.
 *
 * @returns Whether that push channel is live, so the board's timed re-read can stand down.
 */
export function useOwnerSettingsPush(projectId: string, enabled: boolean): boolean {
  const client = useQueryClient();
  const info = useServerInfo();
  const capable = info !== "loading" && info.factory_project_settings_changes === true;
  const watching = enabled && capable;
  // A failed settings read keeps the timed re-read on until a later read succeeds.
  const settingsFailed = useSyncExternalStore(
    useCallback((listener: () => void) => client.getQueryCache().subscribe(listener), [client]),
    () => client.getQueryState(factoryKeys.settings(projectId))?.status === "error",
    () => false,
  );
  const live = useSyncExternalStore(
    subscribeSettingsStatus,
    () =>
      watching &&
      !settingsFailed &&
      factorySettingsSocket.routesToProject() &&
      factorySettingsSocket.acceptsChanges("settings"),
    () => false,
  );
  useEffect(() => {
    if (!watching) return;
    return watchProjectSettings((frame) => {
      if (
        (frame.type === "settings_changed" && frame.project_id === projectId) ||
        frame.type === "snapshot"
      ) {
        void client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      }
    });
  }, [client, projectId, watching]);
  return live;
}
