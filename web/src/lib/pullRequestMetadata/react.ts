// How React surfaces read the pull request metadata catalog: the catalog while its gate is on,
// a session's catalog where its host serves one, and the entries of the pull requests shown.

import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { getSessionHost, subscribeSessionHostChanges } from "@/lib/sessionHost";
import {
  usePullRequestCapabilityServed,
  usePullRequestPageRoute,
} from "@/pullRequestPage/pullRequestPageRoute";

import type { PullRequestMetadataClient } from "./client";
import {
  pullRequestMetadataClient,
  pullRequestMetadataEnabled,
  pullRequestMetadataScheduler,
} from "./lifecycle";
import type { Need, PullRequestMetadataScheduler, Target } from "./scheduler";
import { COLD_FILL_CAPABILITY, REVALIDATE_CAPABILITY } from "./transport";
import type { CatalogEntry } from "./types";

export interface PullRequestMetadataCatalog {
  client: PullRequestMetadataClient;
  scheduler: PullRequestMetadataScheduler;
}

const noSubscription = () => () => {};

/**
 * The catalog while `pull_request_metadata_sdk` is on where the new pull request design shows,
 * else null. With the gate off this creates nothing: no client, scheduler or database.
 */
export function usePullRequestMetadataCatalog(): PullRequestMetadataCatalog | null {
  const serverInfo = useServerInfo();
  const userId = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const enabled = pullRequestMetadataEnabled(serverInfo);
  return useMemo(() => {
    if (!enabled) return null;
    const scheduler = pullRequestMetadataScheduler(userId);
    const client = pullRequestMetadataClient(userId);
    return scheduler && client ? { client, scheduler } : null;
  }, [enabled, userId]);
}

export interface PullRequestMetadataSessionCatalog extends PullRequestMetadataCatalog {
  /** Whether the session's host serves the catalog, so its surfaces may ask for reads. */
  asks: boolean;
  /** Whether the catalog has loaded what this device kept, so a missing entry means none. */
  hydrated: boolean;
  /** The host the session is bound to now, or null while that isn't known. */
  hostId: string | null;
}

/**
 * The catalog for `sessionId`'s pull requests: only where its host lists a metadata mode and
 * hasn't turned the catalog off for the session, else null and its surfaces read as before.
 * With `paintWhileLoading`, it's also given while the host's capabilities load, to show what
 * the catalog kept, with `asks` false until they're served.
 */
export function usePullRequestMetadataSession(
  sessionId: string | null | undefined,
  options: { paintWhileLoading?: boolean } = {},
): PullRequestMetadataSessionCatalog | null {
  const catalog = usePullRequestMetadataCatalog();
  const session = sessionId ?? "";
  const route = usePullRequestPageRoute(session);
  const coldFill = usePullRequestCapabilityServed(session, COLD_FILL_CAPABILITY);
  const revalidate = usePullRequestCapabilityServed(session, REVALIDATE_CAPABILITY);
  const scheduler = catalog?.scheduler ?? null;
  const disabled = useSyncExternalStore(
    scheduler ? (listener) => scheduler.subscribeHosts(listener) : noSubscription,
    () => (scheduler && session ? scheduler.hostDisabled(session) : false),
    () => false,
  );
  const client = catalog?.client ?? null;
  // With the catalog off, nothing listens for host changes.
  const hostId = useSyncExternalStore(client ? subscribeSessionHostChanges : noSubscription, () =>
    client && session ? getSessionHost(session) : null,
  );
  const [hydratedClient, setHydratedClient] = useState<PullRequestMetadataClient | null>(null);
  useEffect(() => {
    if (!client) return undefined;
    let current = true;
    void client.ready.then(() => {
      if (current) setHydratedClient(client);
    });
    return () => {
      current = false;
    };
  }, [client]);
  const hydrated = client !== null && hydratedClient === client;
  const asks = coldFill || revalidate;
  const painting = options.paintWhileLoading === true && route === "loading";
  const shown = !!catalog && !!session && !disabled && (asks || painting);
  return useMemo(
    () => (shown && catalog ? { ...catalog, asks, hydrated, hostId } : null),
    [shown, catalog, asks, hydrated, hostId],
  );
}

/**
 * Each target's catalog entry, by URL, re-rendering whenever any read records one. A target
 * whose `needOf` gives a need is asked for while it's shown; one with null is only watched.
 */
export function usePullRequestMetadataEntries(
  catalog: PullRequestMetadataCatalog | null,
  targets: readonly Target[],
  needOf: (target: Target) => Need | null,
): ReadonlyMap<string, CatalogEntry> {
  const needs = targets.map((target) => needOf(target));
  const wantsKey = JSON.stringify(targets.map((target, index) => [target, needs[index]]));
  // What to want is decided on each render; the effect runs when that changes.
  const latest = useRef({ targets, needs });
  latest.current = { targets, needs };
  useEffect(() => {
    if (!catalog) return undefined;
    const releases = latest.current.targets.flatMap((target, index) => {
      const need = latest.current.needs[index];
      return need ? [catalog.scheduler.want(target, need)] : [];
    });
    return () => {
      for (const release of releases) release();
    };
  }, [catalog, wantsKey]);

  const targetsKey = JSON.stringify(targets);
  const subscribe = useMemo(() => {
    if (!catalog) return noSubscription;
    const watched = JSON.parse(targetsKey) as Target[];
    return (listener: () => void) => {
      const stops = watched.map((target) =>
        catalog.client.subscribeTarget(target.sessionId, target.githubHost, target.url, listener),
      );
      return () => {
        for (const stop of stops) stop();
      };
    };
  }, [catalog, targetsKey]);
  // The same map until an entry changes, as `useSyncExternalStore` needs.
  const snapshot = useRef<{
    entries: (CatalogEntry | undefined)[];
    map: Map<string, CatalogEntry>;
  }>({ entries: [], map: new Map() });
  const read = () => {
    const entries = catalog
      ? targets.map((target) =>
          catalog.client.lookup(target.sessionId, target.githubHost, target.url),
        )
      : [];
    const previous = snapshot.current;
    const same =
      entries.length === previous.entries.length &&
      entries.every((entry, index) => entry === previous.entries[index]);
    if (same) return previous.map;
    const map = new Map<string, CatalogEntry>();
    entries.forEach((entry, index) => {
      if (entry) map.set(targets[index].url, entry);
    });
    snapshot.current = { entries, map };
    return map;
  };
  return useSyncExternalStore(subscribe, read, read);
}
