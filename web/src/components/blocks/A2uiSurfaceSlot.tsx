import { Component, lazy, Suspense, useState, type ReactNode } from "react";

import { A2UI_BUILT } from "@/a2ui/built";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import type { A2uiSurfaceMutationItem } from "@/lib/conversationItems";

// The renderer and its @a2ui/* packages load only when a surface first renders, and
// exist only in builds with VITE_OMNIGENT_A2UI. This compares the env literal, not
// A2UI_BUILT: the bundler drops a dead import() only when its condition is a literal
// at scan time, and an imported constant is folded too late to skip the chunk.
const loadA2uiSurfaceBlock =
  import.meta.env.VITE_OMNIGENT_A2UI === "true" ? () => import("@/a2ui/A2uiSurfaceBlock") : null;
// A lazy component keeps a failed load, so a retry needs a fresh one.
let LazyA2uiSurfaceBlock = loadA2uiSurfaceBlock ? lazy(loadA2uiSurfaceBlock) : null;

/** Keeps a renderer chunk that fails to load to this surface, rather than the whole app. */
class ChunkErrorBoundary extends Component<
  { fallback: ReactNode; children: ReactNode },
  { failed: boolean }
> {
  override state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  override render() {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

/** Whether this build includes the A2UI renderer and the server has the feature on. */
export function useA2uiEnabled(): boolean {
  const info = useServerInfo();
  return A2UI_BUILT && isFeatureEnabled(info, "a2ui");
}

/** A surface's title, or its surface id when it has none. */
export function a2uiSurfaceTitle(title: string | null, surfaceId: string): string {
  return title || surfaceId;
}

/** A surface's place in the transcript: the live surface at its anchor, a compact row elsewhere. */
export function A2uiSurfaceSlot({
  item,
  anchor,
}: {
  item: A2uiSurfaceMutationItem;
  anchor: boolean;
}) {
  const enabled = useA2uiEnabled();
  const title = a2uiSurfaceTitle(item.title, item.surface_id);
  if (anchor && !enabled) {
    // With the feature off the surface is a one-line row and the renderer never loads.
    return (
      <div data-testid="a2ui-surface-row" className="not-prose py-1 text-sm text-muted-foreground">
        <span className="text-foreground">{title}</span>
      </div>
    );
  }
  if (!anchor) {
    return (
      <div
        data-testid="a2ui-surface-update"
        className="not-prose py-1 text-sm text-muted-foreground"
      >
        {item.closed ? "Closed" : "Updated"} <span className="text-foreground">{title}</span>
      </div>
    );
  }
  return <A2uiSurfaceAnchor instanceId={item.instance_id} title={title} />;
}

/** The live surface itself, loading the renderer chunk on first use. */
export function A2uiSurfaceAnchor({ instanceId, title }: { instanceId: string; title: string }) {
  const [attempt, setAttempt] = useState(0);
  if (!LazyA2uiSurfaceBlock || !loadA2uiSurfaceBlock) return null;
  const Block = LazyA2uiSurfaceBlock;
  const retry = () => {
    LazyA2uiSurfaceBlock = lazy(loadA2uiSurfaceBlock);
    setAttempt((count) => count + 1);
  };
  const failed = (
    <div className="not-prose flex items-center gap-2 py-1 text-sm text-muted-foreground">
      <span className="text-foreground">{title}</span>
      <span>Couldn't load this form</span>
      <Button type="button" variant="outline" size="sm" onClick={retry}>
        Retry
      </Button>
    </div>
  );
  return (
    <ChunkErrorBoundary key={attempt} fallback={failed}>
      <Suspense fallback={<Spinner />}>
        <Block instanceId={instanceId} title={title} />
      </Suspense>
    </ChunkErrorBoundary>
  );
}
