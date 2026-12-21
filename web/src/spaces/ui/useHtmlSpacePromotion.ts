// Coordinates promoting an HTML file to a Space, updating an already-linked Space, opening it,
// and sharing it through PermissionsModal.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { spaceSharingAvailable, spaceTemplatesAvailable } from "@/lib/permissionsApi";
import { getSpaceRevision, type Space } from "@/spaces/api/spaceApi";
import {
  COLLECTION_NAME_PATTERN,
  htmlMatchesPublishedSpace,
  readHtmlSpaceId,
  readHtmlSpaceManifest,
} from "./htmlSpaceMetadata";
import {
  type ObservedDataCollection,
  type RememberedHtmlSpaceLink,
  clearRememberedHtmlSpaceLink,
  getRememberedHtmlSpaceLinkEntry,
  promoteHtmlToSpace,
} from "./promoteHtmlToSpace";
import { spaceErrorMessage } from "./spaceNavigation";
import { SPACES_KEY, isSpaceUnavailable, useSpace } from "./spaceQueries";
import { useOpenSpaceInPlace } from "./useOpenSpaceInPlace";

// Reads the published revision directly (not /content) so viewing an HTML file never mutates the
// viewer's opened-Space shelf.
function spaceRevisionCompareQuery(spaceId: string, revisionId: string) {
  return {
    queryKey: [...SPACES_KEY, "revision-compare", spaceId, revisionId] as const,
    queryFn: ({ signal }: { signal: AbortSignal }) => getSpaceRevision(spaceId, revisionId, signal),
    staleTime: Infinity,
  };
}

export type HtmlSpaceLinkStatus = "none" | "loading" | "resolved" | "unavailable" | "error";

interface ActionSnapshot {
  enabled: boolean;
  sourceUnsaved: boolean;
  html: string;
  metaSpaceId: string | null;
  path: string;
  locatorKey: string;
  linkedSpace: Space | null;
  linkStatus: HtmlSpaceLinkStatus;
  observedCollections: ObservedDataCollection[];
  writeBack?: (updatedHtml: string) => Promise<void>;
  verifySourceUnchanged?: (expectedHtml: string) => Promise<boolean>;
}

export interface UseHtmlSpacePromotionOptions {
  /** Active only when Spaces are enabled and a non-truncated HTML file is loaded. */
  enabled: boolean;
  /** True while the Source editor has unsaved edits or a save in flight (blocks stale publishes). */
  sourceUnsaved?: boolean;
  html: string | null;
  path: string;
  /** Identifies this file location for read-only fallback links across tab switches. */
  locatorKey: string;
  /** Writes updated HTML (with the Space ID meta tag) back when atomic write-back is supported. */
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
  /** True while the Source editor has unsaved or saving edits. */
  sourceUnsaved: boolean;
  /** The linked Space resolved from the server, or null if unlinked / unavailable / unresolved. */
  linkedSpace: Space | null;
  /** Distinguishes unlinked or 404/403 Spaces from pending or transiently failed lookups. */
  linkStatus: HtmlSpaceLinkStatus;
  /** True while a linked Space lookup is pending or failed transiently (not 404/403). */
  linkUnresolved: boolean;
  /** True while checking the linked Space's metadata. */
  checkingLink: boolean;
  canPublishToLinked: boolean;
  canReadLinked: boolean;
  canShare: boolean;
  hasUnpublishedChanges: boolean;
  /** True when the HTML's inline manifest declares data capabilities. */
  declaresData: boolean;
  /** Records a Data API collection touched in local SDK preview along with read/write intent. */
  recordPreviewCollection: (collection: string, write?: boolean) => void;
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
  sourceUnsaved = false,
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
  // Scoped to `locatorKey` synchronously so switching files never reads the previous file's link.
  const [rememberedState, setRememberedState] = useState<{
    locatorKey: string;
    link: RememberedHtmlSpaceLink | null;
  } | null>(null);
  const rememberedLink =
    rememberedState?.locatorKey === locatorKey
      ? rememberedState.link
      : getRememberedHtmlSpaceLinkEntry(locatorKey);

  // An explicit local override applies only while the file still carries the inline ID it replaced.
  const activeRememberedSpaceId =
    rememberedLink && rememberedLink.replacedMetaId === metaSpaceId ? rememberedLink.spaceId : null;
  const effectiveSpaceId = enabled ? (activeRememberedSpaceId ?? metaSpaceId) : null;
  const spaceQuery = useSpace(effectiveSpaceId);

  // Drop a stale session-fallback link when the server says that Space is gone or inaccessible.
  useEffect(() => {
    if (activeRememberedSpaceId && spaceQuery.isError && isSpaceUnavailable(spaceQuery.error)) {
      clearRememberedHtmlSpaceLink(locatorKey);
      setRememberedState({ locatorKey, link: null });
    }
  }, [activeRememberedSpaceId, locatorKey, spaceQuery.error, spaceQuery.isError]);

  const linkedSpace =
    effectiveSpaceId !== null && spaceQuery.data?.id === effectiveSpaceId ? spaceQuery.data : null;

  const linkStatus: HtmlSpaceLinkStatus = useMemo(() => {
    if (!enabled || effectiveSpaceId === null) return "none";
    if (linkedSpace) return "resolved";
    if (spaceQuery.isError) {
      return isSpaceUnavailable(spaceQuery.error) ? "unavailable" : "error";
    }
    return "loading";
  }, [effectiveSpaceId, enabled, linkedSpace, spaceQuery.error, spaceQuery.isError]);

  const linkUnresolved = linkStatus === "loading" || linkStatus === "error";

  const publishedRevision = linkedSpace?.published_revision ?? null;
  const canComparePublished = Boolean(
    enabled && linkedSpace?.permissions.publish && publishedRevision,
  );
  const revisionQuery = useQuery({
    ...spaceRevisionCompareQuery(linkedSpace?.id ?? "", publishedRevision ?? ""),
    enabled: canComparePublished,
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
    if (!enabled || !linkedSpace?.permissions.publish || html === null) return false;
    if (!publishedRevision) return true;
    if (!revisionQuery.data) return false;
    return !htmlMatchesPublishedSpace(html, revisionQuery.data.html);
  }, [enabled, html, linkedSpace, publishedRevision, revisionQuery.data]);

  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [shareTarget, setShareTarget] = useState<Space | null>(null);
  const [shareOpen, setShareOpen] = useState(false);
  useEffect(() => {
    setShareOpen(false);
    setShareTarget(null);
  }, [locatorKey, metaSpaceId]);

  const observedCollectionsRef = useRef(new Map<string, boolean>());
  useEffect(() => {
    observedCollectionsRef.current.clear();
  }, [locatorKey]);
  const recordPreviewCollection = useCallback((collection: string, write = false) => {
    if (!COLLECTION_NAME_PATTERN.test(collection)) return;
    observedCollectionsRef.current.set(
      collection,
      Boolean(observedCollectionsRef.current.get(collection)) || write,
    );
  }, []);

  const latestRef = useRef({
    enabled,
    sourceUnsaved,
    html,
    metaSpaceId,
    path,
    locatorKey,
    writeBack,
    verifySourceUnchanged,
    linkedSpace,
    linkStatus,
  });
  latestRef.current = {
    enabled,
    sourceUnsaved,
    html,
    metaSpaceId,
    path,
    locatorKey,
    writeBack,
    verifySourceUnchanged,
    linkedSpace,
    linkStatus,
  };

  const captureSnapshot = useCallback((): ActionSnapshot | null => {
    const current = latestRef.current;
    if (!current.enabled || current.sourceUnsaved || current.html === null) return null;
    const observedCollections: ObservedDataCollection[] = [];
    for (const [name, write] of observedCollectionsRef.current) {
      observedCollections.push({ name, write });
    }
    return {
      enabled: current.enabled,
      sourceUnsaved: current.sourceUnsaved,
      html: current.html,
      metaSpaceId: current.metaSpaceId,
      path: current.path,
      locatorKey: current.locatorKey,
      linkedSpace: current.linkedSpace,
      linkStatus: current.linkStatus,
      observedCollections,
      writeBack: current.writeBack,
      verifySourceUnchanged: current.verifySourceUnchanged,
    };
  }, []);

  const isSameFileContext = (snapshot: ActionSnapshot): boolean =>
    latestRef.current.enabled &&
    latestRef.current.locatorKey === snapshot.locatorKey &&
    latestRef.current.metaSpaceId === snapshot.metaSpaceId;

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
              !isSameFileContext(snapshot) ||
              latestRef.current.sourceUnsaved ||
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
        const stillSameContext = isSameFileContext(snapshot);
        if (stillSameContext) {
          if (!result.wroteMeta) {
            setRememberedState({
              locatorKey: snapshot.locatorKey,
              link: {
                spaceId: result.space.id,
                replacedMetaId: snapshot.metaSpaceId,
              },
            });
          } else {
            setRememberedState({ locatorKey: snapshot.locatorKey, link: null });
          }
        }
        if (options?.openShare && stillSameContext) {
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
        if (!snapshot?.linkedSpace || snapshot.linkStatus !== "resolved") return null;
        return executePromotion(snapshot, snapshot.linkedSpace, options);
      }, null),
    [captureSnapshot, executePromotion, runExclusive],
  );

  const share = useCallback(
    () =>
      runExclusive(async () => {
        // Bind the file snapshot and target Space together before any await so switching files
        // or changing the inline ID mid-flight can never publish another file to this Space.
        const snapshot = captureSnapshot();
        if (!snapshot) return;
        // Never silently fork a duplicate Space while an existing link is unresolved.
        if (snapshot.linkStatus === "loading") return;
        if (snapshot.linkStatus === "error") {
          toast.error("Couldn’t check the linked Space. Try again or publish as a new Space.");
          return;
        }
        const target = snapshot.linkedSpace;
        if (target && target.permissions.manage) {
          let needsUpdate = !target.published_revision;
          if (!needsUpdate && target.published_revision && target.permissions.publish) {
            try {
              const published = await queryClient.ensureQueryData(
                spaceRevisionCompareQuery(target.id, target.published_revision),
              );
              needsUpdate = !htmlMatchesPublishedSpace(snapshot.html, published.html);
            } catch (error) {
              if (isSameFileContext(snapshot)) {
                toast.error(
                  `Couldn’t check “${target.name}” before sharing: ${spaceErrorMessage(error)}`,
                );
              }
              return;
            }
          }
          if (!isSameFileContext(snapshot) || latestRef.current.sourceUnsaved) {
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
    sourceUnsaved,
    linkedSpace,
    linkStatus,
    linkUnresolved,
    checkingLink: linkStatus === "loading",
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
