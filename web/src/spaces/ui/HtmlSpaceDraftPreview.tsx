// Renders an HTML file that uses the Space SDK as a local preview inside SpaceFrame's in-memory
// preview mode, and offers promotion once the page uses or declares server-backed data.

import { useCallback, useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import type { Space, SpaceContent } from "@/spaces/api/spaceApi";
import { SpaceFrame } from "@/spaces/host/SpaceFrame";
import { SPACE_MUTATING_METHODS, type SpaceMethod } from "@/spaces/sdk/spaceProtocol";
import { deriveHtmlSpaceName, readHtmlSpaceManifest } from "./htmlSpaceMetadata";
import type { HtmlSpacePromotionState } from "./useHtmlSpacePromotion";

const DATA_METHOD_PREFIX = "data.v1.";

function shortContentKey(html: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < html.length; i += 1) {
    hash ^= html.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return `draft-${html.length}-${(hash >>> 0).toString(16)}`;
}

function localDraftSpace(name: string, revisionKey: string): Space {
  return {
    id: "local-draft",
    name,
    owner_id: "",
    viewer_id: "",
    published_revision: revisionKey,
    version: null,
    permissions: { read: true, write_data: true, publish: false, manage: false },
  };
}

export interface HtmlSpaceDraftPreviewProps {
  content: string;
  path: string;
  promotion: HtmlSpacePromotionState;
}

export function HtmlSpaceDraftPreview({ content, path, promotion }: HtmlSpaceDraftPreviewProps) {
  const manifestResult = useMemo(() => readHtmlSpaceManifest(content), [content]);
  const revisionKey = useMemo(() => shortContentKey(content), [content]);
  const name = useMemo(
    () => deriveHtmlSpaceName(content, path, manifestResult.manifest?.name),
    [content, manifestResult.manifest?.name, path],
  );
  const app = useMemo(() => localDraftSpace(name, revisionKey), [name, revisionKey]);
  const spaceContent = useMemo<SpaceContent>(() => {
    const capabilities = new Set<string>(manifestResult.manifest?.capabilities ?? []);
    // Local previews always allow in-memory data calls so pages can be tried before publishing.
    capabilities.add("data.read");
    capabilities.add("data.write");
    const viewerScopes: Record<string, "viewer"> = {};
    for (const [collection, scope] of Object.entries(
      manifestResult.manifest?.collection_scopes ?? {},
    )) {
      if (scope === "viewer") viewerScopes[collection] = "viewer";
    }
    return {
      revision_id: revisionKey,
      html: content,
      sdk_version: 1,
      capabilities: [...capabilities],
      ...(Object.keys(viewerScopes).length > 0 ? { collection_scopes: viewerScopes } : {}),
    };
  }, [content, manifestResult.manifest, revisionKey]);

  const [usedDataApi, setUsedDataApi] = useState(false);
  useEffect(() => {
    setUsedDataApi(false);
  }, [promotion.locatorKey, revisionKey]);

  const handlePreviewRpc = useCallback(
    (method: SpaceMethod, params: Record<string, unknown>) => {
      if (!method.startsWith(DATA_METHOD_PREFIX)) return;
      setUsedDataApi(true);
      if (typeof params.collection === "string") {
        promotion.recordPreviewCollection(params.collection, SPACE_MUTATING_METHODS.has(method));
      }
    },
    [promotion],
  );

  const showPersistBanner = usedDataApi || promotion.declaresData;
  const linked = promotion.linkedSpace;

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="html-space-draft-preview">
      {manifestResult.error && (
        <div
          role="alert"
          className="flex shrink-0 items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive"
        >
          <span>{manifestResult.error}</span>
        </div>
      )}
      {showPersistBanner && (
        <div
          role="status"
          data-testid="html-space-persist-banner"
          className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-muted/50 px-4 py-2 text-xs text-muted-foreground"
        >
          {promotion.linkStatus === "loading" ? (
            <>
              <span>Local preview — checking linked Space…</span>
              <Button type="button" size="xs" variant="outline" disabled>
                Checking Space…
              </Button>
            </>
          ) : promotion.linkStatus === "error" ? (
            <>
              <span>Local preview — couldn’t check linked Space.</span>
              <Button
                type="button"
                size="xs"
                variant="outline"
                disabled={promotion.busy}
                onClick={() => void promotion.publishNew()}
              >
                Publish as new Space
              </Button>
            </>
          ) : linked && promotion.canPublishToLinked && promotion.hasUnpublishedChanges ? (
            <>
              <span>Local preview — unpublished changes for “{linked.name}”.</span>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  size="xs"
                  variant="default"
                  disabled={promotion.busy}
                  onClick={() => void promotion.updateLinked()}
                >
                  Update Space
                </Button>
                <Button
                  type="button"
                  size="xs"
                  variant="outline"
                  disabled={promotion.busy}
                  onClick={promotion.openLinked}
                >
                  Open Space
                </Button>
              </div>
            </>
          ) : linked && promotion.canReadLinked ? (
            <>
              <span>Local preview — live data is in “{linked.name}”.</span>
              <Button
                type="button"
                size="xs"
                variant="outline"
                disabled={promotion.busy}
                onClick={promotion.openLinked}
              >
                Open Space
              </Button>
            </>
          ) : (
            <>
              <span>Local preview — data isn’t saved yet.</span>
              <Button
                type="button"
                size="xs"
                variant="default"
                disabled={promotion.busy}
                onClick={() => void promotion.publishNew()}
              >
                Publish to persist data
              </Button>
            </>
          )}
        </div>
      )}
      <div className="flex min-h-0 flex-1">
        <SpaceFrame
          key={`${promotion.locatorKey}:${revisionKey}`}
          app={app}
          content={spaceContent}
          onRevisionChanged={() => undefined}
          preview
          previewRecords={manifestResult.manifest?.collection_defaults}
          onPreviewRpc={handlePreviewRpc}
        />
      </div>
    </div>
  );
}
