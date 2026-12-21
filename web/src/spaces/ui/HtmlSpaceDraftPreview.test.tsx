// Guards HtmlSpaceDraftPreview banner states for local SDK HTML previews and invalid manifests.

import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Space } from "@/spaces/api/spaceApi";
import type { SpaceFrameProps } from "@/spaces/host/SpaceFrame";
import { HtmlSpaceDraftPreview } from "./HtmlSpaceDraftPreview";
import type { HtmlSpacePromotionState } from "./useHtmlSpacePromotion";

let capturedFrameProps: SpaceFrameProps | null = null;

vi.mock("@/spaces/host/SpaceFrame", () => ({
  SpaceFrame: (props: SpaceFrameProps) => {
    capturedFrameProps = props;
    return <div data-testid="mock-space-frame">{props.app.name}</div>;
  },
}));

function makePromotion(overrides: Partial<HtmlSpacePromotionState> = {}): HtmlSpacePromotionState {
  return {
    enabled: true,
    locatorKey: "session:s1:board.html",
    busy: false,
    sourceUnsaved: false,
    linkedSpace: null,
    linkStatus: "none",
    linkUnresolved: false,
    checkingLink: false,
    canPublishToLinked: false,
    canReadLinked: false,
    canShare: true,
    hasUnpublishedChanges: false,
    declaresData: false,
    recordPreviewCollection: vi.fn(),
    publishNew: vi.fn(async () => null),
    updateLinked: vi.fn(async () => null),
    share: vi.fn(async () => undefined),
    openLinked: vi.fn(),
    shareTarget: null,
    shareOpen: false,
    setShareOpen: vi.fn(),
    ...overrides,
  };
}

describe("HtmlSpaceDraftPreview", () => {
  afterEach(() => {
    cleanup();
    capturedFrameProps = null;
  });

  it("shows the Publish to persist data banner once the preview runs a data RPC", () => {
    const promotion = makePromotion();
    render(
      <HtmlSpaceDraftPreview
        content="<html><body><script>window.omnigent.connect()</script></body></html>"
        path="todo.html"
        promotion={promotion}
      />,
    );

    expect(screen.queryByTestId("html-space-persist-banner")).toBeNull();
    expect(capturedFrameProps?.preview).toBe(true);

    // Simulate the page calling data.v1.create inside the preview frame.
    act(() => {
      capturedFrameProps?.onPreviewRpc?.("data.v1.create", { collection: "todos" });
    });
    expect(promotion.recordPreviewCollection).toHaveBeenCalledWith("todos", true);
    expect(screen.getByTestId("html-space-persist-banner")).toHaveTextContent(
      /data isn’t saved yet/,
    );
  });

  it("shows Publish to persist data when manifest declares data capabilities and invokes publishNew", () => {
    const promotion = makePromotion({ declaresData: true });
    const html = `<html><head>
      <script type="application/json" id="omnigent-space-manifest">
      {"name":"Team Board","capabilities":["data.read","data.write"],"collections":{"cards":{"type":"object"}}}
      </script>
    </head><body></body></html>`;

    render(<HtmlSpaceDraftPreview content={html} path="board.html" promotion={promotion} />);

    expect(screen.getByTestId("html-space-persist-banner")).toHaveTextContent(
      /data isn’t saved yet/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Publish to persist data" }));
    expect(promotion.publishNew).toHaveBeenCalledTimes(1);
  });

  it("shows Update Space and Open Space when linked with unpublished changes", () => {
    const linkedSpace: Space = {
      id: "sp_board",
      name: "Team Board",
      owner_id: "alice@example.com",
      viewer_id: "alice@example.com",
      published_revision: "rev_1",
      version: "v1",
      permissions: { read: true, write_data: true, publish: true, manage: true },
    };
    const promotion = makePromotion({
      declaresData: true,
      linkedSpace,
      canPublishToLinked: true,
      canReadLinked: true,
      hasUnpublishedChanges: true,
    });

    render(
      <HtmlSpaceDraftPreview
        content="<html><body><script>window.omnigent.connect()</script></body></html>"
        path="board.html"
        promotion={promotion}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Update Space" }));
    expect(promotion.updateLinked).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Open Space" }));
    expect(promotion.openLinked).toHaveBeenCalledTimes(1);
  });

  it("surfaces malformed omnigent-space-manifest JSON inline", () => {
    render(
      <HtmlSpaceDraftPreview
        content='<script type="application/json" id="omnigent-space-manifest">{bad</script>'
        path="broken.html"
        promotion={makePromotion()}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(/invalid JSON/i);
  });
});
