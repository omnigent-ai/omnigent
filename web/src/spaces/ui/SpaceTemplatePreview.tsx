// A template's page running in a frame with its sample records in memory: nothing is saved.
import { useMemo } from "react";

import type { Space, SpaceContent } from "@/spaces/api/spaceApi";
import { LazySpaceFrame } from "@/spaces/host/CachedSpaceFrame";
import type { PreviewRecords } from "@/spaces/host/previewRpc";

/** The stand-in space a preview runs as: its data is readable and writable, nothing else. */
function previewSpace(name: string): Space {
  return {
    id: "preview",
    name,
    owner_id: "",
    viewer_id: "",
    published_revision: "preview",
    version: null,
    permissions: { read: true, write_data: true, publish: false, manage: false },
  };
}

export function SpaceTemplatePreview({
  name,
  content,
  records,
  height,
}: {
  name: string;
  content: SpaceContent;
  /** The records the preview starts with. Remount it (by `key`) to start it with others. */
  records?: PreviewRecords;
  height: number;
}) {
  const app = useMemo(() => previewSpace(name), [name]);
  return (
    <div className="flex min-h-0" style={{ height }}>
      <LazySpaceFrame
        app={app}
        content={content}
        onRevisionChanged={() => undefined}
        preview
        previewRecords={records}
      />
    </div>
  );
}
