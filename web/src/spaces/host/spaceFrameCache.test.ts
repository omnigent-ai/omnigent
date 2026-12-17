import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SpaceFrameProps } from "./SpaceFrame";
import {
  SPACE_FRAME_CACHE_LIMIT,
  cachedSpaceFrames,
  dropSpaceFrames,
  hideSpaceFrame,
  markSpaceFramesUsed,
  mountSpaceFrameParking,
  noteSpaceFrameStarted,
  resetSpaceFrameCache,
  showSpaceFrame,
  spaceFrameCacheReady,
  stopSpaceFrame,
  subscribeSpaceFrames,
  unmarkSpaceFramesUsed,
  updateSpaceFrame,
  usedSpaceFrameContent,
} from "./spaceFrameCache";
import { installMoveBefore } from "./spaceFrameCacheTestUtils";

function propsFor(spaceId: string): SpaceFrameProps {
  return {
    app: {
      id: spaceId,
      viewer_id: "viewer@example.com",
      permissions: { read: true, write_data: true, publish: false, manage: false },
    } as SpaceFrameProps["app"],
    content: { revision_id: "rev-1" } as SpaceFrameProps["content"],
    onRevisionChanged: () => {},
  };
}

/** Shows a frame whose page has connected: one its place can leave to be kept. */
function showStarted(key: string, place: HTMLElement, props: SpaceFrameProps) {
  const frame = showSpaceFrame(key, place, props);
  noteSpaceFrameStarted(frame.id);
  return frame;
}

function slot(): HTMLDivElement {
  return document.body.appendChild(document.createElement("div"));
}

describe("the space frame cache", () => {
  let parking: HTMLDivElement;
  let uninstall: () => void;
  let unmount: () => void;

  beforeEach(() => {
    uninstall = installMoveBefore();
    parking = document.body.appendChild(document.createElement("div"));
    unmount = mountSpaceFrameParking(parking);
  });
  afterEach(() => {
    unmount();
    resetSpaceFrameCache();
    uninstall();
    document.body.replaceChildren();
  });

  it("is ready only with a parking element, in a browser that can move a frame", () => {
    expect(spaceFrameCacheReady()).toBe(true);
    unmount();
    expect(spaceFrameCacheReady()).toBe(false);

    uninstall();
    const stop = mountSpaceFrameParking(parking);
    // Any other move reloads the frame, so nothing is kept there.
    expect(spaceFrameCacheReady()).toBe(false);
    stop();
  });

  it("keeps a hidden frame at its size and hands the same one to the next place that asks", () => {
    const first = slot();
    const shown = showStarted("space-1:rev-1", first, propsFor("space-1"));
    expect(shown.host.parentElement).toBe(first);
    vi.spyOn(shown.host, "getBoundingClientRect").mockReturnValue({
      width: 640,
      height: 480,
    } as DOMRect);

    hideSpaceFrame(shown.id);
    expect(shown.host.parentElement).toBe(parking);
    // Its page keeps the size it had, so it does not lay out again for a smaller one.
    expect(shown.host.style.width).toBe("640px");
    expect(shown.host.style.height).toBe("480px");
    expect(cachedSpaceFrames()).toMatchObject([{ id: shown.id, shown: false }]);

    const second = slot();
    const again = showStarted("space-1:rev-1", second, propsFor("space-1"));
    expect(again.id).toBe(shown.id);
    expect(again.host).toBe(shown.host);
    expect(again.host.parentElement).toBe(second);
    expect(again.host.getAttribute("style")).toBeNull();
    expect(cachedSpaceFrames()).toMatchObject([{ id: shown.id, shown: true }]);
  });

  it("starts a second frame while the first still shows, and keeps the last of the two shown", () => {
    const first = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    const second = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    expect(second.id).not.toBe(first.id);

    hideSpaceFrame(first.id);
    // Its space still shows in the other place, so nothing of it waits off screen.
    expect(first.host.isConnected).toBe(false);
    hideSpaceFrame(second.id);

    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual([second.id]);
  });

  it("drops a kept frame of the space's older revision when the new one shows", () => {
    const old = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    const other = showStarted("space-2:rev-1", slot(), propsFor("space-2"));
    hideSpaceFrame(old.id);
    hideSpaceFrame(other.id);

    const current = showStarted("space-1:rev-2", slot(), propsFor("space-1"));

    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual([other.id, current.id]);
    expect(old.host.isConnected).toBe(false);
  });

  it("keeps the most recently hidden frames, up to its limit", () => {
    const frames = Array.from({ length: SPACE_FRAME_CACHE_LIMIT + 2 }, (_unused, index) =>
      showStarted(`space-${index}:rev-1`, slot(), propsFor(`space-${index}`)),
    );
    for (const frame of frames) hideSpaceFrame(frame.id);

    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual(
      frames.slice(2).map((frame) => frame.id),
    );
    expect(frames[0].host.isConnected).toBe(false);
    expect(frames[1].host.isConnected).toBe(false);
  });

  it("does not keep a frame whose page stopped", () => {
    const shown = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    stopSpaceFrame(shown.id);
    // It stays where it shows, with its notice, until its place goes.
    expect(cachedSpaceFrames()).toHaveLength(1);

    hideSpaceFrame(shown.id);

    expect(cachedSpaceFrames()).toEqual([]);
    expect(shown.host.isConnected).toBe(false);
  });

  it("does not keep a frame whose page has not connected", () => {
    // Kept, it would start off screen, where its first reads are refused and never asked again.
    const shown = showSpaceFrame("space-1:rev-1", slot(), propsFor("space-1"));

    hideSpaceFrame(shown.id);

    expect(cachedSpaceFrames()).toEqual([]);
    expect(shown.host.isConnected).toBe(false);
  });

  it("keeps a frame whose page stopped and then connected again", () => {
    const shown = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    stopSpaceFrame(shown.id);
    // Loaded again by the viewer: a working page.
    noteSpaceFrameStarted(shown.id);

    hideSpaceFrame(shown.id);

    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual([shown.id]);
    expect(shown.host.parentElement).toBe(parking);
  });

  it("drops a kept frame that stops, or learns its revision changed", () => {
    const stopped = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    const outdated = showStarted("space-2:rev-1", slot(), propsFor("space-2"));
    hideSpaceFrame(stopped.id);
    hideSpaceFrame(outdated.id);

    stopSpaceFrame(stopped.id);
    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual([outdated.id]);
    cachedSpaceFrames()[0].props.onRevisionChanged();

    expect(cachedSpaceFrames()).toEqual([]);
  });

  it("keeps a kept frame the viewer used when it learns its revision changed", () => {
    const shown = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    markSpaceFramesUsed("space-1:rev-1");
    hideSpaceFrame(shown.id);

    cachedSpaceFrames()[0].props.onRevisionChanged();

    // What they typed is in it: it waits for them to come back and choose to reload.
    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual([shown.id]);
    expect(shown.host.isConnected).toBe(true);
    expect(usedSpaceFrameContent(propsFor("space-1").app)).toBe(shown.props.content);

    // A page that stopped is no use to them, used or not.
    stopSpaceFrame(shown.id);
    expect(cachedSpaceFrames()).toEqual([]);
  });

  it("keeps a used frame of an older revision when a newer one shows, until its viewer's access changes", () => {
    const used = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    markSpaceFramesUsed("space-1:rev-1");
    hideSpaceFrame(used.id);

    // A newer revision shows meanwhile: the page with their draft is still there to go back to.
    const newer = showStarted("space-1:rev-2", slot(), propsFor("space-1"));
    expect(usedSpaceFrameContent(propsFor("space-1").app)).toBe(used.props.content);
    hideSpaceFrame(newer.id);

    // With other access, what the page could do is not what they may do now: it goes.
    const reader = propsFor("space-1");
    reader.app = { ...reader.app, permissions: { ...reader.app.permissions, write_data: false } };
    showStarted("space-1:rev-2:reader", slot(), reader);
    expect(used.host.isConnected).toBe(false);
    expect(usedSpaceFrameContent(reader.app)).toBeUndefined();
  });

  it("no longer keeps a frame for its draft once the viewer chose to reload", () => {
    const used = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    markSpaceFramesUsed("space-1:rev-1");
    unmarkSpaceFramesUsed("space-1:rev-1");
    hideSpaceFrame(used.id);

    showStarted("space-1:rev-2", slot(), propsFor("space-1"));

    expect(used.host.isConnected).toBe(false);
  });

  it("leaves a kept frame without its last place's comment action", () => {
    const shown = showStarted("space-1:rev-1", slot(), {
      ...propsFor("space-1"),
      onAddComment: () => {},
    });
    hideSpaceFrame(shown.id);
    expect(cachedSpaceFrames()[0].props.onAddComment).toBeUndefined();
  });

  it("drops a frame whose place left the page before it could be kept", () => {
    const place = slot();
    const shown = showStarted("space-1:rev-1", place, propsFor("space-1"));
    place.remove();

    hideSpaceFrame(shown.id);

    expect(cachedSpaceFrames()).toEqual([]);
  });

  it("drops a deleted space's kept frames and leaves the others", () => {
    const deleted = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    const other = showStarted("space-2:rev-1", slot(), propsFor("space-2"));
    hideSpaceFrame(deleted.id);
    hideSpaceFrame(other.id);

    dropSpaceFrames("space-1");

    expect(cachedSpaceFrames().map((frame) => frame.id)).toEqual([other.id]);
  });

  it("does not keep the frame of a deleted space that a place still shows", () => {
    const shown = showStarted("space-1:rev-1", slot(), propsFor("space-1"));

    dropSpaceFrames("space-1");
    expect(cachedSpaceFrames()).toHaveLength(1);
    // Its page loading again does not bring the space back.
    noteSpaceFrameStarted(shown.id);
    hideSpaceFrame(shown.id);

    expect(cachedSpaceFrames()).toEqual([]);
  });

  it("drops every frame when the parking element goes", () => {
    const kept = showStarted("space-1:rev-1", slot(), propsFor("space-1"));
    hideSpaceFrame(kept.id);
    showStarted("space-2:rev-1", slot(), propsFor("space-2"));

    unmount();

    expect(cachedSpaceFrames()).toEqual([]);
    expect(kept.host.isConnected).toBe(false);
  });

  it("tells its listeners of a shown frame's new props, and not of the same ones", () => {
    const props = propsFor("space-1");
    const shown = showStarted("space-1:rev-1", slot(), props);
    const listener = vi.fn();
    const unsubscribe = subscribeSpaceFrames(listener);

    updateSpaceFrame(shown.id, { ...props });
    expect(listener).not.toHaveBeenCalled();

    updateSpaceFrame(shown.id, { ...props, sessionId: "session-1" });
    expect(listener).toHaveBeenCalledTimes(1);
    expect(cachedSpaceFrames()[0].props.sessionId).toBe("session-1");
    unsubscribe();
  });
});
