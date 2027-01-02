import { useState } from "react";
import { Spinner } from "@/components/ui/spinner";

/**
 * Frames an extension page's same-origin path. Unlike a bundle page it is not
 * sandboxed: the operator who installed the extension chose to trust that path.
 */
export function ExtensionFrameHost({ title, framePath }: { title: string; framePath: string }) {
  const [loaded, setLoaded] = useState(false);
  return (
    <div className="extension-view-host relative flex h-full min-h-0 w-full flex-col overflow-hidden pt-14 md:pt-12">
      {/* oxlint-disable-next-line iframe-missing-sandbox -- a same-origin page the operator installed; a sandbox with scripts and same-origin would not hold */}
      <iframe
        title={title}
        src={framePath}
        onLoad={() => setLoaded(true)}
        className="min-h-0 w-full flex-1 border-0 bg-background"
      />
      {!loaded && (
        <div className="extension-view-status absolute inset-x-0 bottom-0 top-14 flex items-center justify-center bg-background md:top-12">
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading extension" />
        </div>
      )}
    </div>
  );
}
