import { act, cleanup, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { CachedSpaceFrame, LazySpaceFrame, SpaceFrameCacheHost } from "./CachedSpaceFrame";
import type { SpaceFrameProps } from "./SpaceFrame";
import { cachedSpaceFrames, resetSpaceFrameCache } from "./spaceFrameCache";
import { installMoveBefore } from "./spaceFrameCacheTestUtils";

const frameMounts = vi.hoisted(() => ({ count: 0, fail: false, connects: true }));

// The real frame is covered by its own tests; here it shows what the cache gives it.
vi.mock("./SpaceFrame", () => ({
  SpaceFrame: ({ app, sessionId, parked, preview, onStarted }: SpaceFrameProps) => {
    useEffect(() => {
      frameMounts.count += 1;
      if (frameMounts.connects) onStarted?.();
      // Only as the frame mounts.
    }, []); // eslint-disable-line react-hooks/exhaustive-deps
    if (frameMounts.fail) throw new Error("render failed");
    return (
      <div
        data-testid="frame"
        data-space={app.id}
        data-session={sessionId ?? ""}
        data-parked={String(parked ?? false)}
        data-preview={String(preview ?? false)}
      />
    );
  },
}));

const APP = { id: "space-1", name: "Team board" } as SpaceFrameProps["app"];
const CONTENT = { revision_id: "rev-1" } as SpaceFrameProps["content"];

function Page({ sessionId, preview }: { sessionId?: string; preview?: boolean }) {
  return (
    <div data-testid="page">
      <CachedSpaceFrame
        cacheKey="space-1:rev-1"
        app={APP}
        content={CONTENT}
        onRevisionChanged={() => {}}
        sessionId={sessionId}
        preview={preview}
      />
    </div>
  );
}

function App({ page }: { page: React.ReactNode }) {
  return (
    <>
      <SpaceFrameCacheHost />
      {page}
    </>
  );
}

describe("CachedSpaceFrame", () => {
  let uninstall: () => void;
  beforeAll(async () => {
    render(<LazySpaceFrame app={APP} content={CONTENT} onRevisionChanged={() => {}} preview />);
    await screen.findByTestId("frame");
    cleanup();
  });
  beforeEach(() => {
    frameMounts.count = 0;
    frameMounts.fail = false;
    frameMounts.connects = true;
    uninstall = installMoveBefore();
  });
  afterEach(() => {
    resetSpaceFrameCache();
    uninstall();
  });

  it("keeps the frame running when its page goes, and shows the same one when the page is back", async () => {
    const view = render(<App page={<Page sessionId="session-1" />} />);
    const frame = await screen.findByTestId("frame");
    expect(screen.getByTestId("page").contains(frame)).toBe(true);
    expect(frame.dataset.parked).toBe("false");

    view.rerender(<App page={null} />);
    // Off screen, out of reach, and told it is parked: the same element, never unmounted.
    expect(screen.getByTestId("frame")).toBe(frame);
    expect(screen.getByTestId("space-frame-parking").contains(frame)).toBe(true);
    expect(screen.getByTestId("space-frame-parking").hasAttribute("inert")).toBe(true);
    expect(frame.dataset.parked).toBe("true");

    // Beside another session: the same running frame, with that session to send its work to.
    view.rerender(<App page={<Page sessionId="session-2" />} />);
    expect(screen.getByTestId("frame")).toBe(frame);
    expect(screen.getByTestId("page").contains(frame)).toBe(true);
    expect(frame.dataset.parked).toBe("false");
    expect(frame.dataset.session).toBe("session-2");
    expect(frameMounts.count).toBe(1);
  });

  it("starts a new frame for a page left before its frame's page connected", () => {
    frameMounts.connects = false;
    const view = render(<App page={<Page />} />);
    const frame = screen.getByTestId("frame");

    view.rerender(<App page={null} />);
    // Kept, its page would start off screen with its first reads refused.
    expect(screen.queryByTestId("frame")).toBeNull();
    expect(cachedSpaceFrames()).toEqual([]);

    view.rerender(<App page={<Page />} />);
    expect(screen.getByTestId("frame")).not.toBe(frame);
    expect(frameMounts.count).toBe(2);
  });

  it("runs its own frame where there is no cache, and for a preview", () => {
    const alone = render(<Page />);
    expect(screen.getByTestId("page").contains(screen.getByTestId("frame"))).toBe(true);
    alone.unmount();
    expect(screen.queryByTestId("frame")).toBeNull();
    expect(cachedSpaceFrames()).toEqual([]);

    const view = render(<App page={<Page preview />} />);
    expect(screen.getByTestId("frame").dataset.preview).toBe("true");
    view.rerender(<App page={null} />);
    // A preview's data is its own each time: nothing of it is kept.
    expect(screen.queryByTestId("frame")).toBeNull();
  });

  it("runs its own frame in a browser that would reload a moved one", () => {
    uninstall();
    const view = render(<App page={<Page />} />);
    expect(screen.getByTestId("page").contains(screen.getByTestId("frame"))).toBe(true);
    view.rerender(<App page={null} />);
    expect(screen.queryByTestId("frame")).toBeNull();
    uninstall = installMoveBefore();
  });

  it("does not keep a frame that failed to render", () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const view = render(<App page={<Page />} />);
    frameMounts.fail = true;
    act(() => view.rerender(<App page={<Page sessionId="session-1" />} />));
    expect(screen.getByRole("alert")).toBeInTheDocument();

    frameMounts.fail = false;
    view.rerender(<App page={null} />);

    expect(cachedSpaceFrames()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
    errors.mockRestore();
  });

  it("drops its frames when the cache itself goes", () => {
    const view = render(<App page={<Page />} />);
    view.rerender(<App page={null} />);
    expect(cachedSpaceFrames()).toHaveLength(1);
    view.unmount();
    expect(cachedSpaceFrames()).toEqual([]);
  });
});
