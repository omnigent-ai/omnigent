// A space's frame as a page shows it: handed to the frame cache where there is one, so leaving
// the page keeps the frame running off screen and coming back shows it as it was.
import { lazy, Suspense, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";

import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";

import type { SpaceFrameProps } from "./SpaceFrame";
import {
  cachedSpaceFrames,
  canMoveSpaceFrames,
  hideSpaceFrame,
  mountSpaceFrameParking,
  noteSpaceFrameStarted,
  showSpaceFrame,
  spaceFrameCacheReady,
  stopSpaceFrame,
  subscribeSpaceFrames,
  updateSpaceFrame,
} from "./spaceFrameCache";

const SpaceFrame = lazy(() => import("./SpaceFrame").then((m) => ({ default: m.SpaceFrame })));

export function LazySpaceFrame(props: SpaceFrameProps) {
  return (
    <RenderErrorBoundary name="this space">
      <Suspense fallback={null}>
        <SpaceFrame {...props} />
      </Suspense>
    </RenderErrorBoundary>
  );
}

type CachedSpaceFrameProps = Omit<SpaceFrameProps, "parked" | "onStopped" | "onStarted"> & {
  /** What the frame runs: a place asking with the same key gets the same running frame. */
  cacheKey: string;
  /**
   * Told when the frame this place got was kept from an earlier place with state of its own:
   * a page the viewer used, or one that already learned a newer revision is published.
   */
  onRestored?: (state: { used: boolean; revisionChanged: boolean }) => void;
};

/**
 * The place that shows a kept frame; the frame itself renders in `SpaceFrameCacheHost`. A page
 * with no cache mounted by the time this place is runs its own frame here instead.
 */
function SpaceFrameSlot({ cacheKey, onRestored, ...props }: CachedSpaceFrameProps) {
  const cached = useSyncExternalStore(subscribeSpaceFrames, spaceFrameCacheReady);
  const [own, setOwn] = useState(false);
  const slotRef = useRef<HTMLDivElement>(null);
  const frameIdRef = useRef<string | null>(null);
  const propsRef = useRef(props);
  propsRef.current = props;
  const onRestoredRef = useRef(onRestored);
  onRestoredRef.current = onRestored;
  const release = () => {
    const id = frameIdRef.current;
    frameIdRef.current = null;
    if (id !== null) hideSpaceFrame(id);
  };
  useLayoutEffect(() => {
    const slot = slotRef.current;
    // Read here, not while rendering: a cache mounting in the same commit is ready by now.
    const ready = slot !== null && spaceFrameCacheReady();
    setOwn(!ready);
    if (!ready) {
      release();
      return;
    }
    // Held already: the cache coming up in the commit that mounted this place runs this twice.
    if (frameIdRef.current !== null) return;
    const { id, used, revisionChanged } = showSpaceFrame(cacheKey, slot, propsRef.current);
    frameIdRef.current = id;
    // Told here, where the frame is handed over: a place rendered before the last one let
    // go of the frame could not have seen its state.
    if (used || revisionChanged) onRestoredRef.current?.({ used, revisionChanged });
  }, [cacheKey, cached]);
  // The place is going: its frame is kept, or goes with it.
  useLayoutEffect(() => release, []);
  useLayoutEffect(() => {
    if (frameIdRef.current !== null) updateSpaceFrame(frameIdRef.current, props);
  });
  return (
    <div ref={slotRef} data-space-frame-slot="" className="flex min-h-0 flex-1 flex-col">
      {own && <LazySpaceFrame {...props} />}
    </div>
  );
}

/**
 * A space's frame. With the frame cache mounted it shows the frame kept for `cacheKey`, or starts
 * one the cache keeps when this place goes. A preview runs its own, as does every place in a
 * browser that would reload a moved frame.
 */
export function CachedSpaceFrame({ cacheKey, onRestored, ...props }: CachedSpaceFrameProps) {
  if (props.preview || !canMoveSpaceFrames()) return <LazySpaceFrame key={cacheKey} {...props} />;
  return <SpaceFrameSlot key={cacheKey} cacheKey={cacheKey} onRestored={onRestored} {...props} />;
}

// Off screen, out of the layout and out of reach of focus and assistive technology. A kept frame
// keeps the size it had there, so its page does not lay out again for a smaller one.
const PARKING_STYLE = {
  position: "fixed",
  left: 0,
  top: 0,
  width: 0,
  height: 0,
  overflow: "hidden",
  visibility: "hidden",
  pointerEvents: "none",
} as const;

/**
 * Runs every space frame the cache holds, shown or kept, each in its own element. Mounted once,
 * above the pages that show spaces, so a frame outlives the page that showed it.
 */
export function SpaceFrameCacheHost() {
  const parkingRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const parking = parkingRef.current;
    if (!parking) return undefined;
    // Set here: React 18 does not know the attribute.
    parking.setAttribute("inert", "");
    return mountSpaceFrameParking(parking);
  }, []);
  const frames = useSyncExternalStore(subscribeSpaceFrames, cachedSpaceFrames);
  return (
    <>
      <div
        ref={parkingRef}
        data-testid="space-frame-parking"
        aria-hidden="true"
        style={PARKING_STYLE}
      />
      {frames.map((frame) =>
        createPortal(
          // A frame that fails to render is not kept; its place can show a new one.
          <RenderErrorBoundary name="this space" onError={() => stopSpaceFrame(frame.id)}>
            <Suspense fallback={null}>
              <SpaceFrame
                {...frame.props}
                parked={!frame.shown}
                onStopped={() => stopSpaceFrame(frame.id)}
                onStarted={() => noteSpaceFrameStarted(frame.id)}
              />
            </Suspense>
          </RenderErrorBoundary>,
          frame.host,
          frame.id,
        ),
      )}
    </>
  );
}
