import { startTransition, Suspense } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { EmbeddedProvider } from "@/lib/embedded";
import { setOmnigentHostConfig, type HtmlPreviewFrameProps } from "@/lib/host";
import type { Comment } from "@/hooks/useComments";
import { HtmlCommentViewer } from "./HtmlCommentViewer";
import { connectHtmlPreviewBridge, requestedScrollRestore } from "@/test/htmlPreviewBridge";
import { BRIDGE_MSG } from "./htmlCommentBridge";
import { getSavedScrollTop, saveScrollTop } from "./useScrollRestore";

// Permissions gate the floating "Add comment" button; default to editable.
vi.mock("@/hooks/usePermissions", () => ({
  useCanEdit: vi.fn(() => true),
  useCanComment: vi.fn(() => true),
}));

beforeEach(() => {
  setOmnigentHostConfig({});
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function renderViewer(
  content: string,
  truncated = false,
  embedded = false,
  scrollKey: string | null = null,
  selectionActionContainer?: HTMLElement | null,
) {
  const viewer = (
    <HtmlCommentViewer
      conversationId="conv_1"
      scrollKey={scrollKey}
      content={content}
      truncated={truncated}
      comments={[]}
      activeSelection={null}
      onSetActiveSelection={() => {}}
      selectionActionContainer={selectionActionContainer}
    />
  );
  return render(embedded ? <EmbeddedProvider>{viewer}</EmbeddedProvider> : viewer);
}

function HostPreviewFrame({ htmlContent, iframeRef, onLoad }: HtmlPreviewFrameProps) {
  return (
    <iframe
      title="Host preview"
      srcDoc={htmlContent}
      ref={iframeRef}
      onLoad={onLoad}
      sandbox="allow-scripts"
    />
  );
}

describe("HtmlCommentViewer", () => {
  it("warns when a host frame loads without exposing its iframe ref", () => {
    vi.useFakeTimers();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    function HostPreviewWithoutRef({ htmlContent, onLoad }: HtmlPreviewFrameProps) {
      return (
        <iframe
          title="Host preview without ref"
          srcDoc={htmlContent}
          onLoad={onLoad}
          sandbox="allow-scripts"
        />
      );
    }
    setOmnigentHostConfig({ htmlPreviewFrame: HostPreviewWithoutRef });
    renderViewer("<p>Host artifact</p>", false, true);

    fireEvent.load(screen.getByTitle("Host preview without ref"));

    expect(warn).toHaveBeenCalledWith(
      "HTML comment bridge cannot connect: preview frame did not expose its content window.",
    );
    expect(vi.getTimerCount()).toBe(0);
  });

  it("passes prepared HTML and connects the bridge through the host-supplied frame", () => {
    setOmnigentHostConfig({ htmlPreviewFrame: HostPreviewFrame });
    const { rerender } = renderViewer(
      "<html><head></head><body><p>Host artifact</p></body></html>",
      false,
      true,
    );
    const iframe = screen.getByTitle<HTMLIFrameElement>("Host preview");
    expect(screen.queryByTitle("HTML preview")).toBeNull();
    const srcDoc = iframe.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain("<p>Host artifact</p>");
    expect(srcDoc).toContain('<base target="_blank">');
    expect(srcDoc).toContain("<script data-omni-nonce=");
    expect(srcDoc).toContain("omni-html-comment");
    expect(srcDoc).not.toContain("htmlCommentBridgeRuntime.js");

    if (!iframe.contentWindow) throw new Error("Host preview has no content window");
    const postMessage = vi.spyOn(iframe.contentWindow, "postMessage");
    fireEvent.load(iframe);
    expect(postMessage).toHaveBeenCalledWith(
      { source: "omni-html-comment", nonce: expect.any(String), type: "omni:init" },
      "*",
      [expect.anything()],
    );

    rerender(
      <EmbeddedProvider>
        <HtmlCommentViewer
          conversationId="conv_1"
          scrollKey={null}
          content="<p>Updated artifact</p>"
          truncated={false}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
        />
      </EmbeddedProvider>,
    );
    const updatedIframe = screen.getByTitle<HTMLIFrameElement>("Host preview");
    expect(updatedIframe).not.toBe(iframe);
    expect(updatedIframe.getAttribute("srcdoc")).toContain("<p>Updated artifact</p>");
  });

  it("renders the preview in a sandboxed iframe that still withholds allow-same-origin", () => {
    const { container } = renderViewer("<html><body><p>doc</p></body></html>");
    const iframe = container.querySelector('iframe[title="HTML preview"]') as HTMLIFrameElement;
    expect(iframe).not.toBeNull();
    const sandbox = iframe.getAttribute("sandbox") ?? "";
    expect(sandbox).toContain("allow-scripts");
    // The security-critical invariant: the opaque origin must be preserved so
    // untrusted artifact HTML can never reach the host app.
    expect(sandbox).not.toContain("allow-same-origin");
  });

  it("injects the bridge inline in standalone mode without a network fetch", () => {
    const { container } = renderViewer("<html><head></head><body><p>doc</p></body></html>");
    const iframe = container.querySelector('iframe[title="HTML preview"]') as HTMLIFrameElement;
    const srcDoc = iframe.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain("<script data-omni-nonce=");
    expect(srcDoc).not.toContain("htmlCommentBridgeRuntime.js");
    expect(srcDoc).toContain("omni-html-comment");
    expect(srcDoc).toContain('<base target="_blank">');
  });

  it("preserves the sandboxed srcdoc preview for older embed hosts without a frame component", () => {
    const { container } = renderViewer(
      "<html><head></head><body><p>doc</p></body></html>",
      false,
      true,
    );
    const iframe = container.querySelector('iframe[title="HTML preview"]') as HTMLIFrameElement;
    const srcDoc = iframe.getAttribute("srcdoc") ?? "";
    expect(iframe.getAttribute("sandbox")).toContain("allow-scripts");
    expect(iframe.getAttribute("sandbox")).not.toContain("allow-same-origin");
    expect(srcDoc).toContain("<script src=");
    expect(srcDoc).toContain("htmlCommentBridgeRuntime.js");
    expect(srcDoc).toContain("data-omni-nonce=");
    expect(srcDoc).not.toContain("new Function");
  });

  it("starts the diagnostic timer only after the iframe loads", () => {
    vi.useFakeTimers();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { container } = renderViewer("<body><p>doc</p></body>");
    const iframe = container.querySelector('iframe[title="HTML preview"]') as HTMLIFrameElement;

    expect(vi.getTimerCount()).toBe(0);
    act(() => vi.advanceTimersByTime(5_000));
    expect(warn).not.toHaveBeenCalled();

    act(() => iframe.dispatchEvent(new Event("load")));
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    act(() => vi.advanceTimersByTime(5_000));

    expect(warn).toHaveBeenCalledWith(
      "HTML comment bridge did not become ready; comments are unavailable.",
    );
    const srcDoc = iframe.getAttribute("srcdoc") ?? "";
    expect(srcDoc).not.toContain("htmlCommentBridgeRuntime.js");
  });

  it("shows the truncated banner only when truncated", () => {
    const { queryByText, rerender } = renderViewer("<body>x</body>", false);
    expect(queryByText(/truncated/i)).toBeNull();
    rerender(
      <HtmlCommentViewer
        conversationId="conv_1"
        scrollKey={null}
        content="<body>x</body>"
        truncated={true}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
      />,
    );
    expect(queryByText(/truncated/i)).not.toBeNull();
  });

  it("does not show the floating Add-comment button before any selection", () => {
    renderViewer("<body><p>doc</p></body>");
    expect(document.querySelector("[data-add-comment-btn]")).toBeNull();
  });
});

describe("HtmlCommentViewer scroll position", () => {
  it("saves the frame's reported offset and restores it when the preview remounts", async () => {
    const key = "html-preview:conv_1:plan.html";
    const first = renderViewer("<body><p>plan</p></body>", false, false, key);
    expect(requestedScrollRestore()).toBeNull();
    const { port, send } = await connectHtmlPreviewBridge(
      screen.getByTitle<HTMLIFrameElement>("HTML preview"),
    );
    send({ type: BRIDGE_MSG.scroll, top: 760 });
    await waitFor(() => expect(getSavedScrollTop(key)).toBe(760));
    port.close();
    first.unmount();

    // Switching back to the tab or session mounts a fresh preview for the file.
    renderViewer("<body><p>plan</p></body>", false, false, key);
    expect(requestedScrollRestore()).toMatchObject({ top: 760 });
  });

  it("returns to the saved offset when the agent rewrites the file", async () => {
    const key = "html-preview:conv_1:live.html";
    saveScrollTop(key, 300);
    const { rerender } = renderViewer("<body><p>v1</p></body>", false, false, key);
    const rewrite = (content: string) =>
      rerender(
        <HtmlCommentViewer
          conversationId="conv_1"
          scrollKey={key}
          content={content}
          truncated={false}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
        />,
      );
    saveScrollTop(key, 512);
    rewrite("<body><p>v2</p></body>");
    expect(requestedScrollRestore()).toMatchObject({ top: 512 });

    // The rewritten frame reports its own offset, which the next rewrite restores.
    const { send } = await connectHtmlPreviewBridge(
      screen.getByTitle<HTMLIFrameElement>("HTML preview"),
    );
    send({ type: BRIDGE_MSG.scroll, top: 140 });
    await waitFor(() => expect(getSavedScrollTop(key)).toBe(140));
    rewrite("<body><p>v3</p></body>");
    expect(requestedScrollRestore()).toMatchObject({ top: 140 });
  });

  it("saves a frame's offset under its own file while navigation to another file suspends", async () => {
    const key = "html-preview:conv_1:suspended.html";
    const nextKey = "html-preview:conv_1:next.html";
    const pending = new Promise<void>(() => {});
    const attempted = vi.fn();
    function Suspend({ blocked }: { blocked: boolean }) {
      if (blocked) {
        attempted();
        throw pending;
      }
      return null;
    }
    const tree = (scrollKey: string, blocked: boolean) => (
      <Suspense fallback={<div>Loading navigation</div>}>
        <HtmlCommentViewer
          conversationId="conv_1"
          scrollKey={scrollKey}
          content="<body><p>plan</p></body>"
          truncated={false}
          comments={[]}
          activeSelection={null}
          onSetActiveSelection={() => {}}
        />
        <Suspend blocked={blocked} />
      </Suspense>
    );
    const view = render(tree(key, false));
    const { send } = await connectHtmlPreviewBridge(
      screen.getByTitle<HTMLIFrameElement>("HTML preview"),
    );

    // The viewer renders for the next file, but the navigation never commits.
    act(() => {
      startTransition(() => {
        view.rerender(tree(nextKey, true));
      });
    });
    expect(attempted).toHaveBeenCalled();
    send({ type: BRIDGE_MSG.scroll, top: 420 });
    await waitFor(() => expect(getSavedScrollTop(key)).toBe(420));
    expect(getSavedScrollTop(nextKey)).toBeUndefined();
    view.rerender(tree(key, false));
  });
});

describe("HtmlCommentViewer zoom", () => {
  /** Return the preview iframe and its zoom wrapper. */
  function previewParts() {
    const iframe = screen.getByTitle<HTMLIFrameElement>("HTML preview");
    return { iframe, zoomBox: iframe.parentElement as HTMLElement };
  }

  it("scales only the preview for zoom requests from the frame and shows the level", async () => {
    renderViewer("<body><p>doc</p></body>");
    const { iframe, zoomBox } = previewParts();
    const { port, send } = await connectHtmlPreviewBridge(iframe);
    const badge = screen.getByTestId("html-preview-zoom");
    expect(zoomBox.style.transform).toBe("");
    expect(badge.textContent).toBe("");

    send({ type: BRIDGE_MSG.zoom, action: "in" });
    await waitFor(() => expect(zoomBox.style.transform).toBe("scale(1.1)"));
    expect(zoomBox.style.width).toBe(`${100 / 1.1}%`);
    expect(badge.textContent).toBe("Preview zoom 110%");

    send({ type: BRIDGE_MSG.zoom, action: "in" });
    await waitFor(() => expect(zoomBox.style.transform).toBe("scale(1.25)"));
    send({ type: BRIDGE_MSG.zoom, action: "out" });
    send({ type: BRIDGE_MSG.zoom, action: "out" });
    send({ type: BRIDGE_MSG.zoom, action: "out" });
    await waitFor(() => expect(zoomBox.style.transform).toBe("scale(0.9)"));
    expect(badge.textContent).toBe("Preview zoom 90%");

    send({ type: BRIDGE_MSG.zoom, action: "reset" });
    await waitFor(() => expect(zoomBox.style.transform).toBe(""));
    expect(badge.textContent).toBe("Preview zoom 100%");
    port.close();
  });

  it("hides the zoom level shortly after the last change", async () => {
    renderViewer("<body><p>doc</p></body>");
    const { iframe, zoomBox } = previewParts();
    const { port, send } = await connectHtmlPreviewBridge(iframe);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    send({ type: BRIDGE_MSG.zoom, action: "in" });
    await vi.waitFor(() => expect(zoomBox.style.transform).toBe("scale(1.1)"));
    act(() => vi.advanceTimersByTime(1_000));
    send({ type: BRIDGE_MSG.zoom, action: "in" });
    await vi.waitFor(() => expect(zoomBox.style.transform).toBe("scale(1.25)"));
    // The second change restarts the timer.
    act(() => vi.advanceTimersByTime(1_000));
    expect(screen.getByTestId("html-preview-zoom").textContent).toBe("Preview zoom 125%");
    act(() => vi.advanceTimersByTime(600));
    expect(screen.getByTestId("html-preview-zoom").textContent).toBe("");
    port.close();
  });

  it("keeps the zoom when the content reloads", async () => {
    const { rerender } = renderViewer("<body><p>first</p></body>");
    const { send, port } = await connectHtmlPreviewBridge(previewParts().iframe);
    send({ type: BRIDGE_MSG.zoom, action: "in" });
    await waitFor(() => expect(previewParts().zoomBox.style.transform).toBe("scale(1.1)"));
    rerender(
      <HtmlCommentViewer
        conversationId="conv_1"
        scrollKey={null}
        content="<body><p>rewritten</p></body>"
        truncated={false}
        comments={[]}
        activeSelection={null}
        onSetActiveSelection={() => {}}
      />,
    );
    expect(previewParts().iframe.getAttribute("srcdoc")).toContain("rewritten");
    expect(previewParts().zoomBox.style.transform).toBe("scale(1.1)");
    port.close();
  });

  it.each(["document body", "provided container"])(
    "places the Add-comment button over a selection at the zoomed position in %s",
    async (portalTarget) => {
      const selectionActionContainer =
        portalTarget === "provided container" ? render(<div />).container : undefined;
      if (selectionActionContainer) {
        vi.spyOn(selectionActionContainer, "getBoundingClientRect").mockReturnValue(
          new DOMRect(100, 50, 400, 300),
        );
        Object.defineProperties(selectionActionContainer, {
          offsetWidth: { value: 800 },
          offsetHeight: { value: 600 },
          clientLeft: { value: 2 },
          clientTop: { value: 3 },
          scrollLeft: { value: 7 },
          scrollTop: { value: 11 },
        });
      }
      renderViewer(
        "<body><p>Quarterly revenue</p></body>",
        false,
        false,
        null,
        selectionActionContainer,
      );
      const { iframe, zoomBox } = previewParts();
      vi.spyOn(iframe, "getBoundingClientRect").mockReturnValue(new DOMRect(130, 80, 200, 150));
      const { port, send } = await connectHtmlPreviewBridge(iframe);
      const selectRevenue = (reflow = false) =>
        send({
          type: BRIDGE_MSG.selection,
          text: "revenue",
          occ: 0,
          rect: { left: 40, top: 30, right: 90, bottom: 45 },
          reflow,
        });
      selectRevenue();
      const initialButton = await screen.findByRole("button", { name: "Add comment" });
      expect(initialButton.parentElement).toBe(selectionActionContainer ?? document.body);
      expect(initialButton.style.left).toBe(selectionActionContainer ? "145px" : "170px");
      expect(initialButton.style.top).toBe(selectionActionContainer ? "116px" : "104px");
      expect(initialButton).toHaveClass(selectionActionContainer ? "absolute" : "fixed");
      expect(initialButton).not.toHaveClass(selectionActionContainer ? "fixed" : "absolute");

      // A shortcut that leaves the level unchanged keeps the button in place.
      send({ type: BRIDGE_MSG.zoom, action: "reset" });
      await waitFor(() =>
        expect(screen.getByTestId("html-preview-zoom").textContent).toBe("Preview zoom 100%"),
      );
      expect(screen.getByRole("button", { name: "Add comment" })).toBeTruthy();

      // A real change hides it until the frame reports the reflowed selection.
      for (let step = 0; step < 5; step++) send({ type: BRIDGE_MSG.zoom, action: "in" });
      await waitFor(() => expect(zoomBox.style.transform).toBe("scale(2)"));
      expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();

      selectRevenue(true);
      const button = await screen.findByRole("button", { name: "Add comment" });
      expect(button.style.left).toBe(selectionActionContainer ? "225px" : "210px");
      expect(button.style.top).toBe(selectionActionContainer ? "176px" : "134px");

      // Once dismissed, a later resize of the frame does not bring it back.
      fireEvent.mouseDown(document.body);
      expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
      const stateFlushed = new Promise((resolve) => {
        port.onmessage = (event: MessageEvent<{ type: string }>) => {
          if (event.data.type === BRIDGE_MSG.setComments) resolve(null);
        };
      });
      selectRevenue(true);
      // The viewer answers ready with its state, after handling the earlier report.
      send({ type: BRIDGE_MSG.ready });
      await act(() => stateFlushed);
      expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
      port.close();
    },
  );

  it("does not activate a draft comment from a reflow report", async () => {
    const content = "<body><p>Quarterly revenue</p></body>";
    const start = content.indexOf("revenue");
    const draft: Comment = {
      id: "draft_1",
      conversation_id: "conv_1",
      path: "report.html",
      start_index: start,
      end_index: start + "revenue".length,
      body: "Check this",
      status: "draft",
      created_at: 0,
      updated_at: 0,
      anchor_content: "revenue",
      created_by: null,
    };
    const onSetActiveSelection = vi.fn();
    render(
      <HtmlCommentViewer
        conversationId="conv_1"
        scrollKey={null}
        content={content}
        truncated={false}
        comments={[draft]}
        activeSelection={null}
        onSetActiveSelection={onSetActiveSelection}
      />,
    );
    const { port, send } = await connectHtmlPreviewBridge(previewParts().iframe);
    send({
      type: BRIDGE_MSG.selection,
      text: "revenue",
      occ: 0,
      rect: { left: 40, top: 30, right: 90, bottom: 45 },
      reflow: true,
    });
    // A no-op reset only shows the badge, so it marks the earlier report as handled.
    send({ type: BRIDGE_MSG.zoom, action: "reset" });
    await waitFor(() =>
      expect(screen.getByTestId("html-preview-zoom").textContent).toBe("Preview zoom 100%"),
    );
    expect(onSetActiveSelection).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
    port.close();
  });
});
