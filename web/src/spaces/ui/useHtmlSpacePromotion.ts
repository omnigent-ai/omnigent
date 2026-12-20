// Coordinates promoting an HTML file to a Space, updating an already-linked Space, opening it,
// and sharing it through PermissionsModal.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { spaceSharingAvailable, spaceTemplatesAvailable } from "@/lib/permissionsApi";
import type { Space } from "@/spaces/api/spaceApi";
import {
  COLLECTION_NAME_PATTERN,
  htmlMatchesPublishedSpace,
  readHtmlSpaceId,
  readHtmlSpaceManifest,
} from "./htmlSpaceMetadata";
import {
  clearRememberedHtmlSpaceLink,
  getRememberedHtmlSpaceLink,
  promoteHtmlToSpace,
} from "./promoteHtmlToSpace";
import { spaceErrorMessage } from "./spaceNavigation";
import { isSpaceUnavailable, spaceContentQuery, useSpace } from "./spaceQueries";
import { useOpenSpaceInPlace } from "./useOpenSpaceInPlace";

const PLACEHOLDER_SPACE: Space = {
  id: "",
  name: "",
  owner_id: "",
  viewer_id: "",
  published_revision: null,
  version: null,
  permissions: { read: false, write_data: false, publish: false, manage: false },
};

interface ActionSnapshot {
  enabled: boolean;
  html: string;
  path: string;
  locatorKey: string;
  linkedSpace: Space | null;
  observedCollections: string[];
  writeBack?: (updatedHtml: string) => Promise<void>;
  verifySourceUnchanged?: (expectedHtml: string) => Promise<boolean>;
}

export interface UseHtmlSpacePromotionOptions {
  /** Active only when Spaces are enabled and a non-truncated HTML file is loaded. */
  enabled: boolean;
  html: string | null;
  path: string;
  /** Identifies this file location for read-only fallback links across tab switches. */
  locatorKey: string;
  /** Writes updated HTML (with the Space ID meta tag) back when the file is writable. */
  writeBack?: (updatedHtml: string) => Promise<void>;
  /**
   * Re-reads the live source file and rechecks current write eligibility right before write-back.
   * When omitted, write-back still checks that React's cached file and locator are unchanged.
   */
  verifySourceUnchanged?: (expectedHtml: string) => Promise<boolean>;
}

export interface HtmlSpacePromotionState {
  enabled: boolean;
  locatorKey: string;
  busy: boolean;
  /** The linked Space resolved from the server, or null if unlinked / unavailable. */
  linkedSpace: Space | null;
  /** True while checking the linked Space's metadata. */
  checkingLink: boolean;
  canPublishToLinked: boolean;
  canReadLinked: boolean;
  canShare: boolean;
  hasUnpublishedChanges: boolean;
  /** True when the HTML's inline manifest declares data capabilities. */
  declaresData: boolean;
  /** Collection names touched by the page in local SDK preview. */
  recordPreviewCollection: (collection: string) => void;
  publishNew: (options?: { openShare?: boolean }) => Promise<Space | null>;
  updateLinked: (options?: { openShare?: boolean }) => Promise<Space | null>;
  share: () => Promise<void>;
  openLinked: () => void;
  shareTarget: Space | null;
  shareOpen: boolean;
  setShareOpen: (open: boolean) => void;
}

export function useHtmlSpacePromotion({
  enabled,
  html,
  path,
  locatorKey,
  writeBack,
  verifySourceUnchanged,
}: UseHtmlSpacePromotionOptions): HtmlSpacePromotionState {
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const { open: openSpace } = useOpenSpaceInPlace();
  const sharingAvailable = spaceSharingAvailable(info) || spaceTemplatesAvailable(info);

  const metaSpaceId = useMemo(
    () => (enabled && html !== null ? readHtmlSpaceId(html) : null),
    [enabled, html],
  );
  const [rememberedSpaceId, setRememberedSpaceId] = useState<string | null>(() =>
    getRememberedHtmlSpaceLink(locatorKey, metaSpaceId),
  );
  useEffect(() => {
    setRememberedSpaceId(getRememberedHtmlSpaceLink(locatorKey, metaSpaceId));
  }, [locatorKey, metaSpaceId]);

  // An explicit local override (for example "Publish as new Space" on a read-only file) takes
  // precedence over the inline meta ID it replaced, and invalidates if that inline ID changes.
  const effectiveSpaceId = enabled ? (rememberedSpaceId ?? metaSpaceId) : null;
  const spaceQuery = useSpace(effectiveSpaceId);

  // Drop a stale session-fallback link when the server says that Space is gone or inaccessible.
  useEffect(() => {
    if (rememberedSpaceId && spaceQuery.isError && isSpaceUnavailable(spaceQuery.error)) {
      clearRememberedHtmlSpaceLink(locatorKey);
      setRememberedSpaceId(null);
    }
  }, [locatorKey, rememberedSpaceId, spaceQuery.error, spaceQuery.isError]);

  const linkedSpace =
    effectiveSpaceId !== null && spaceQuery.data?.id === effectiveSpaceId ? spaceQuery.data : null;
  const publishedRevision = linkedSpace?.published_revision ?? null;
  const contentQuery = useQuery({
    ...spaceContentQuery(linkedSpace ?? PLACEHOLDER_SPACE, publishedRevision ?? ""),
    enabled: Boolean(enabled && linkedSpace && publishedRevision),
  });

  const manifestInfo = useMemo(
    () =>
      enabled && html !== null ? readHtmlSpaceManifest(html) : { manifest: null, error: null },
    [enabled, html],
  );
  const declaresData = Boolean(
    manifestInfo.manifest &&
    (manifestInfo.manifest.capabilities.includes("data.read") ||
      manifestInfo.manifest.capabilities.includes("data.write") ||
      Object.keys(manifestInfo.manifest.collections).length > 0),
  );

  const hasUnpublishedChanges = useMemo(() => {
    if (!enabled || !linkedSpace || html === null) return false;
    if (!publishedRevision) return true;
    if (!contentQuery.data) return false;
    return !htmlMatchesPublishedSpace(html, contentQuery.data.html);
  }, [contentQuery.data, enabled, html, linkedSpace, publishedRevision]);

  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [shareTarget, setShareTarget] = useState<Space | null>(null);
  const [shareOpen, setShareOpen] = useState(false);
  useEffect(() => {
    setShareOpen(false);
    setShareTarget(null);
  }, [locatorKey]);

  const observedCollectionsRef = useRef(new Set<string>());
  useEffect(() => {
    observedCollectionsRef.current.clear();
  }, [locatorKey]);
  const recordPreviewCollection = useCallback((collection: string) => {
    if (COLLECTION_NAME_PATTERN.test(collection)) {
      observedCollectionsRef.current.add(collection);
    }
  }, []);

  const latestRef = useRef({
    enabled,
    html,
    path,
    locatorKey,
    writeBack,
    verifySourceUnchanged,
    linkedSpace,
  });
  latestRef.current = {
    enabled,
    html,
    path,
    locatorKey,
    writeBack,
    verifySourceUnchanged,
    linkedSpace,
  };

  const captureSnapshot = useCallback((): ActionSnapshot | null => {
    const current = latestRef.current;
    if (!current.enabled || current.html === null) return null;
    return {
      enabled: current.enabled,
      html: current.html,
      path: current.path,
      locatorKey: current.locatorKey,
      linkedSpace: current.linkedSpace,
      observedCollections: [...observedCollectionsRef.current],
      writeBack: current.writeBack,
      verifySourceUnchanged: current.verifySourceUnchanged,
    };
  }, []);

  const executePromotion = useCallback(
    async (
      snapshot: ActionSnapshot,
      targetSpace?: Space,
      options?: { openShare?: boolean },
    ): Promise<Space | null> => {
      try {
        const result = await promoteHtmlToSpace({
          html: snapshot.html,
          path: snapshot.path,
          targetSpace,
          observedCollections: snapshot.observedCollections,
          writeBack: snapshot.writeBack,
          verifySourceUnchanged: async () => {
            if (
              !latestRef.current.enabled ||
              latestRef.current.locatorKey !== snapshot.locatorKey ||
              latestRef.current.html !== snapshot.html ||
              !latestRef.current.writeBack
            ) {
              return false;
            }
            if (snapshot.verifySourceUnchanged) {
              return snapshot.verifySourceUnchanged(snapshot.html);
            }
            return true;
          },
          locatorKey: snapshot.locatorKey,
          queryClient,
        });
        const stillSameFile =
          latestRef.current.enabled && latestRef.current.locatorKey === snapshot.locatorKey;
        if (stillSameFile) {
          if (!result.wroteMeta) {
            setRememberedSpaceId(result.space.id);
          } else {
            setRememberedSpaceId(null);
          }
        }
        if (options?.openShare && stillSameFile) {
          setShareTarget(result.space);
          setShareOpen(true);
        } else {
          const verb = result.created ? "Published" : "Updated";
          toast.success(`${verb} “${result.space.name}”`, {
            action: {
              label: "Open Space",
              onClick: () => openSpace(result.space),
            },
          });
        }
        return result.space;
      } catch (error) {
        toast.error(
          `Couldn’t ${targetSpace ? "update" : "publish"} Space: ${spaceErrorMessage(error)}`,
        );
        return null;
      }
    },
    [openSpace, queryClient],
  );

  const runExclusive = useCallback(async <T>(work: () => Promise<T>, fallback: T): Promise<T> => {
    if (busyRef.current) return fallback;
    busyRef.current = true;
    setBusy(true);
    try {
      return await work();
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }, []);

  const publishNew = useCallback(
    (options?: { openShare?: boolean }) =>
      runExclusive(async () => {
        const snapshot = captureSnapshot();
        if (!snapshot) return null;
        return executePromotion(snapshot, undefined, options);
      }, null),
    [captureSnapshot, executePromotion, runExclusive],
  );

  const updateLinked = useCallback(
    (options?: { openShare?: boolean }) =>
      runExclusive(async () => {
        const snapshot = captureSnapshot();
        if (!snapshot?.linkedSpace) return null;
        return executePromotion(snapshot, snapshot.linkedSpace, options);
      }, null),
    [captureSnapshot, executePromotion, runExclusive],
  );

  const share = useCallback(
    () =>
      runExclusive(async () => {
        // Bind the file snapshot and target Space together before any await so switching files
        // during a cold published-content read can never publish another file to this Space.
        const snapshot = captureSnapshot();
        if (!snapshot) return;
        const target = snapshot.linkedSpace;
        if (target && target.permissions.manage) {
          let needsUpdate = !target.published_revision;
          if (!needsUpdate && target.published_revision) {
            try {
              const published = await queryClient.ensureQueryData(
                spaceContentQuery(target, target.published_revision),
              );
              needsUpdate = !htmlMatchesPublishedSpace(snapshot.html, published.html);
            } catch (error) {
              if (
                latestRef.current.enabled &&
                latestRef.current.locatorKey === snapshot.locatorKey
              ) {
                toast.error(
                  `Couldn’t check “${target.name}” before sharing: ${spaceErrorMessage(error)}`,
                );
              }
              return;
            }
          }
          if (!latestRef.current.enabled || latestRef.current.locatorKey !== snapshot.locatorKey) {
            return;
          }
          if (needsUpdate && target.permissions.publish) {
            await executePromotion(snapshot, target, { openShare: true });
            return;
          }
          setShareTarget(target);
          setShareOpen(true);
          return;
        }
        await executePromotion(snapshot, undefined, { openShare: true });
      }, undefined),
    [captureSnapshot, executePromotion, queryClient, runExclusive],
  );

  const openLinked = useCallback(() => {
    const target = latestRef.current.linkedSpace;
    if (target) openSpace(target);
  }, [openSpace]);

  return {
    enabled,
    locatorKey,
    busy,
    linkedSpace,
    checkingLink: Boolean(effectiveSpaceId !== null && spaceQuery.isPending),
    canPublishToLinked: Boolean(linkedSpace?.permissions.publish),
    canReadLinked: Boolean(linkedSpace?.permissions.read),
    canShare: sharingAvailable,
    hasUnpublishedChanges,
    declaresData,
    recordPreviewCollection,
    publishNew,
    updateLinked,
    share,
    openLinked,
    shareTarget,
    shareOpen,
    setShareOpen,
  };
}
