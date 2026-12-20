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

export interface UseHtmlSpacePromotionOptions {
  /** Active only when Spaces are enabled and a non-truncated HTML file is loaded. */
  enabled: boolean;
  html: string | null;
  path: string;
  /** Identifies this file location for read-only fallback links across tab switches. */
  locatorKey: string;
  /** Writes updated HTML (with the Space ID meta tag) back when the file is writable. */
  writeBack?: (updatedHtml: string) => Promise<void>;
}

export interface HtmlSpacePromotionState {
  enabled: boolean;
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
    getRememberedHtmlSpaceLink(locatorKey),
  );
  useEffect(() => {
    setRememberedSpaceId(getRememberedHtmlSpaceLink(locatorKey));
  }, [locatorKey]);

  const effectiveSpaceId = enabled ? (metaSpaceId ?? rememberedSpaceId) : null;
  const spaceQuery = useSpace(effectiveSpaceId);

  // Drop a stale session-fallback link when the server says that Space is gone or inaccessible.
  useEffect(() => {
    if (
      !metaSpaceId &&
      rememberedSpaceId &&
      spaceQuery.isError &&
      isSpaceUnavailable(spaceQuery.error)
    ) {
      clearRememberedHtmlSpaceLink(locatorKey);
      setRememberedSpaceId(null);
    }
  }, [locatorKey, metaSpaceId, rememberedSpaceId, spaceQuery.error, spaceQuery.isError]);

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

  const latestRef = useRef({ html, path, locatorKey, writeBack, linkedSpace });
  latestRef.current = { html, path, locatorKey, writeBack, linkedSpace };

  const runPromotion = useCallback(
    async (targetSpace?: Space, options?: { openShare?: boolean }): Promise<Space | null> => {
      if (busyRef.current) return null;
      const snapshot = latestRef.current;
      if (snapshot.html === null) return null;
      busyRef.current = true;
      setBusy(true);
      try {
        const result = await promoteHtmlToSpace({
          html: snapshot.html,
          path: snapshot.path,
          targetSpace,
          observedCollections: [...observedCollectionsRef.current],
          writeBack: snapshot.writeBack,
          isSourceUnchanged: () =>
            latestRef.current.locatorKey === snapshot.locatorKey &&
            latestRef.current.html === snapshot.html,
          locatorKey: snapshot.locatorKey,
          queryClient,
        });
        const stillSameFile = latestRef.current.locatorKey === snapshot.locatorKey;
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
      } finally {
        busyRef.current = false;
        setBusy(false);
      }
    },
    [openSpace, queryClient],
  );

  const publishNew = useCallback(
    (options?: { openShare?: boolean }) => runPromotion(undefined, options),
    [runPromotion],
  );

  const updateLinked = useCallback(
    (options?: { openShare?: boolean }) => {
      const target = latestRef.current.linkedSpace;
      if (!target) return Promise.resolve(null);
      return runPromotion(target, options);
    },
    [runPromotion],
  );

  const share = useCallback(async () => {
    if (busyRef.current) return;
    const target = latestRef.current.linkedSpace;
    const currentHtml = latestRef.current.html;
    if (target && target.permissions.manage) {
      let needsUpdate = !target.published_revision;
      if (!needsUpdate && target.published_revision && currentHtml !== null) {
        try {
          const published = await queryClient.ensureQueryData(
            spaceContentQuery(target, target.published_revision),
          );
          needsUpdate = !htmlMatchesPublishedSpace(currentHtml, published.html);
        } catch {
          needsUpdate = false;
        }
      }
      if (needsUpdate && target.permissions.publish) {
        await runPromotion(target, { openShare: true });
        return;
      }
      setShareTarget(target);
      setShareOpen(true);
      return;
    }
    await runPromotion(undefined, { openShare: true });
  }, [queryClient, runPromotion]);

  const openLinked = useCallback(() => {
    const target = latestRef.current.linkedSpace;
    if (target) openSpace(target);
  }, [openSpace]);

  return {
    enabled,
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
