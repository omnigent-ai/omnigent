// Comment-enabled HTML preview: renders agent-generated HTML in the same
// sandboxed iframe as the read-only preview, but injects a bridge script so
// users can select rendered text and attach review comments — parity with the
// Markdown (TipTap) and code (Monaco/Shiki) comment surfaces.
//
// The default iframe has an opaque origin; an embedded host may provide its own
// isolated content frame. All selection capture and
// highlight painting happens inside the iframe via the injected bridge, relayed
// over a private MessageChannel. See htmlCommentBridge.ts for the protocol and
// trust model.

import { createPortal } from "react-dom";
import { ADD_COMMENT_BUTTON_CLASS_NAME } from "./addCommentButtonStyles";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { MessageSquarePlusIcon } from "lucide-react";
import type { Comment } from "@/hooks/useComments";
import { useCanComment } from "@/hooks/usePermissions";
import { useIsEmbedded } from "@/lib/embedded";
import { getEmbedRoot, getOmnigentHtmlPreviewFrame } from "@/lib/host";
import { randomUUID } from "@/lib/randomUUID";
import { type ActiveSelection, HTML_PREVIEW_SANDBOX } from "./codeViewerHelpers";
import {
  anchorOccurrence,
  BRIDGE_MSG,
  BRIDGE_SOURCE,
  findAnchorInSource,
  injectCommentBridge,
  parseBridgeMessage,
} from "./htmlCommentBridge";
import {
  formatHtmlPreviewZoom,
  htmlPreviewZoomStyle,
  nextHtmlPreviewZoom,
} from "./htmlPreviewZoom";
import { TruncatedBanner } from "./TruncatedBanner";
import { getSelectionActionPosition } from "./selectionActionPosition";
import { getSavedScrollTop, saveScrollTop } from "./useScrollRestore";

// Force a file asset: a data: URL would be blocked by the embed's script-src CSP.
const HTML_COMMENT_BRIDGE_RUNTIME_URL = new URL(
  "./htmlCommentBridgeRuntime.js?no-inline",
  import.meta.url,
).href;
const BRIDGE_READY_TIMEOUT_MS = 5_000;
const ZOOM_BADGE_MS = 1_500;

interface HtmlCommentViewerProps {
  conversationId: string;
  /** Cache key for the preview's scroll offset (null disables persistence). */
  scrollKey: string | null;
  /** Raw HTML source — rendered in the iframe and searched for comment anchors. */
  content: string;
  truncated: boolean;
  comments: Comment[];
  activeSelection: ActiveSelection | null;
  onSetActiveSelection: (sel: ActiveSelection | null) => void;
  selectionActionContainer?: HTMLElement | null;
}

/** Floating "Add comment" button position + the resolved selection it commits. */
interface FloatingAnchor {
  x: number;
  y: number;
  start_index: number;
  end_index: number;
  anchor_content: string;
  /** Hidden until the frame re-reports the selection after a zoom reflow. */
  awaitingReflow: boolean;
}

function genNonce(): string {
  return randomUUID();
}

/** Bridge payload for one comment: its id, anchor text, and which occurrence of
 * that text (by source offset) it belongs to — so repeated anchor text such as
 * a title reused in the body highlights only the commented instance. */
function commentPayload(content: string, c: Comment) {
  const anchor = c.anchor_content ?? "";
  return {
    id: c.id,
    anchor_content: anchor,
    occ: anchorOccurrence(content, anchor, c.start_index),
  };
}

/** Bridge payload for the active selection, or null. */
function activePayload(content: string, sel: ActiveSelection | null) {
  if (!sel) return null;
  return {
    anchor_content: sel.anchor_content,
    occ: anchorOccurrence(content, sel.anchor_content, sel.start_index),
    comment_id: sel.comment_id,
  };
}

export function HtmlCommentViewer({
  conversationId,
  scrollKey,
  content,
  truncated,
  comments,
  activeSelection,
  onSetActiveSelection,
  selectionActionContainer,
}: HtmlCommentViewerProps) {
  const canComment = useCanComment(conversationId);
  const isEmbedded = useIsEmbedded();
  const HtmlPreviewFrame = getOmnigentHtmlPreviewFrame();
  // Only the default srcdoc frame inherits the host CSP. Isolated host frames
  // use the inline bridge to avoid cross-origin requests back to the host.
  const loadBridgeExternally = isEmbedded && !HtmlPreviewFrame;

  // A fresh nonce + srcDoc per content load. The nonce key remounts either frame,
  // re-running the bridge and clearing stale highlights; the frame reopens at the
  // reader's saved offset for this file.
  const { nonce, srcDoc } = useMemo(() => {
    const n = genNonce();
    return {
      nonce: n,
      srcDoc: injectCommentBridge(
        content,
        n,
        loadBridgeExternally ? HTML_COMMENT_BRIDGE_RUNTIME_URL : undefined,
        scrollKey ? (getSavedScrollTop(scrollKey) ?? 0) : 0,
      ),
    };
  }, [content, loadBridgeExternally, scrollKey]);

  const iframeRef = useRef<HTMLIFrameElement>(null);
  const portRef = useRef<MessagePort | null>(null);
  const channelRef = useRef<MessageChannel | null>(null);
  const readyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [floating, setFloating] = useState<FloatingAnchor | null>(null);
  // Preview-only zoom; it survives content reloads, which remount just the frame.
  const [zoom, setZoom] = useState(1);
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  const [zoomBadgeVisible, setZoomBadgeVisible] = useState(false);
  const zoomBadgeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(
    () => () => {
      if (zoomBadgeTimerRef.current !== null) clearTimeout(zoomBadgeTimerRef.current);
    },
    [],
  );

  const clearReadyTimer = useCallback(() => {
    if (readyTimerRef.current !== null) clearTimeout(readyTimerRef.current);
    readyTimerRef.current = null;
  }, []);

  const setIframeRef = useCallback(
    (iframe: HTMLIFrameElement | null) => {
      if (iframeRef.current !== iframe) {
        clearReadyTimer();
        channelRef.current?.port1.close();
        channelRef.current = null;
        portRef.current = null;
      }
      iframeRef.current = iframe;
    },
    [clearReadyTimer],
  );

  // Latest values for the port message handler without re-establishing the channel.
  const commentsRef = useRef(comments);
  commentsRef.current = comments;
  const contentRef = useRef(content);
  contentRef.current = content;
  const onSetActiveSelectionRef = useRef(onSetActiveSelection);
  onSetActiveSelectionRef.current = onSetActiveSelection;
  const activeSelectionRef = useRef(activeSelection);
  activeSelectionRef.current = activeSelection;
  const selectionActionContainerRef = useRef(selectionActionContainer);
  selectionActionContainerRef.current = selectionActionContainer;

  const postState = () => {
    const port = portRef.current;
    if (!port) return;
    port.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setComments,
      comments: commentsRef.current.map((c) => commentPayload(contentRef.current, c)),
    });
    port.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setActive,
      active: activePayload(contentRef.current, activeSelectionRef.current),
    });
  };

  const handleInbound = (raw: unknown) => {
    const msg = parseBridgeMessage(raw, nonce);
    if (!msg) return;
    if (msg.type === BRIDGE_MSG.ready) {
      clearReadyTimer();
      // Flush current state now that the frame is connected.
      postState();
    } else if (msg.type === BRIDGE_MSG.selection) {
      const offsets = findAnchorInSource(contentRef.current, msg.text, msg.occ);
      // Selecting a range that already has a comment activates it (which
      // scrolls the panel to its card) rather than offering to add a new one.
      const existing =
        !msg.reflow &&
        offsets &&
        commentsRef.current.find(
          (c) =>
            c.status === "draft" &&
            c.start_index === offsets.start_index &&
            c.end_index === offsets.end_index,
        );
      if (existing) {
        onSetActiveSelectionRef.current({
          start_index: existing.start_index,
          end_index: existing.end_index,
          anchor_content: existing.anchor_content ?? "",
          comment_id: existing.id,
        });
        setFloating(null);
        return;
      }
      const iframe = iframeRef.current;
      if (!iframe) return;
      const rect = iframe.getBoundingClientRect();
      // The frame reports unscaled coordinates; the zoom wrapper scales them.
      const scale = zoomRef.current;
      const anchor: FloatingAnchor = {
        ...getSelectionActionPosition(
          rect.left + msg.rect.left * scale,
          rect.top + msg.rect.top * scale - 6,
          selectionActionContainerRef.current,
        ),
        start_index: offsets?.start_index ?? 0,
        end_index: offsets?.end_index ?? 0,
        anchor_content: msg.text,
        awaitingReflow: false,
      };
      // A reflow only moves a button that is still offered, never a dismissed one.
      setFloating((current) => (msg.reflow && !current ? null : anchor));
    } else if (msg.type === BRIDGE_MSG.commentClick) {
      const c = commentsRef.current.find((x) => x.id === msg.id);
      if (c) {
        onSetActiveSelectionRef.current({
          start_index: c.start_index,
          end_index: c.end_index,
          anchor_content: c.anchor_content ?? "",
          comment_id: c.id,
        });
      }
      setFloating(null);
    } else if (msg.type === BRIDGE_MSG.selectionCleared) {
      onSetActiveSelectionRef.current(null);
      setFloating(null);
    } else if (msg.type === BRIDGE_MSG.zoom) {
      const next = nextHtmlPreviewZoom(zoomRef.current, msg.action);
      if (next !== zoomRef.current) {
        zoomRef.current = next;
        setZoom(next);
        // The frame resizes and re-reports the selection at its new position.
        setFloating((current) => current && { ...current, awaitingReflow: true });
      }
      setZoomBadgeVisible(true);
      if (zoomBadgeTimerRef.current !== null) clearTimeout(zoomBadgeTimerRef.current);
      zoomBadgeTimerRef.current = setTimeout(() => setZoomBadgeVisible(false), ZOOM_BADGE_MS);
    } else if (msg.type === BRIDGE_MSG.scroll) {
      // A new scrollKey also changes the nonce, so this closure's key is the sender's.
      if (scrollKey) saveScrollTop(scrollKey, msg.top);
    }
  };

  // Parent-initiated handshake on the iframe's load event avoids a ready/listen
  // race and makes the timeout measure the bridge startup, not document parsing.
  const onLoad = () => {
    const win = iframeRef.current?.contentWindow;
    if (!win) {
      console.warn(
        "HTML comment bridge cannot connect: preview frame did not expose its content window.",
      );
      return;
    }
    channelRef.current?.port1.close();
    const channel = new MessageChannel();
    channelRef.current = channel;
    // The port pins this closure, so mutable values in handleInbound must come from refs.
    channel.port1.onmessage = (ev) => handleInbound(ev.data);
    portRef.current = channel.port1;
    // "*" is required for opaque frames; hosts may also use a separate origin.
    // The renderer enforces isolation; the port + nonce bind bridge messages.
    win.postMessage({ source: BRIDGE_SOURCE, nonce, type: BRIDGE_MSG.init }, "*", [channel.port2]);
    clearReadyTimer();
    readyTimerRef.current = setTimeout(() => {
      console.warn("HTML comment bridge did not become ready; comments are unavailable.");
    }, BRIDGE_READY_TIMEOUT_MS);
  };

  // Push comment-list changes into the frame.
  useEffect(() => {
    portRef.current?.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setComments,
      comments: comments.map((c) => commentPayload(content, c)),
    });
  }, [comments, content, nonce]);

  // Push active-selection changes into the frame (drives the active highlight).
  useEffect(() => {
    portRef.current?.postMessage({
      source: BRIDGE_SOURCE,
      nonce,
      type: BRIDGE_MSG.setActive,
      active: activePayload(content, activeSelection),
    });
  }, [activeSelection, content, nonce]);

  // Dismiss the floating button on any mousedown in the parent outside of it.
  // (Clicks inside the iframe are relayed as selection/clear messages instead.)
  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      if (!(e.target as HTMLElement).closest("[data-add-comment-btn]")) setFloating(null);
    };
    document.addEventListener("mousedown", onMouseDown);
    return () => document.removeEventListener("mousedown", onMouseDown);
  }, []);

  const preview = HtmlPreviewFrame ? (
    <HtmlPreviewFrame key={nonce} htmlContent={srcDoc} iframeRef={setIframeRef} onLoad={onLoad} />
  ) : (
    <iframe
      key={nonce}
      ref={setIframeRef}
      onLoad={onLoad}
      srcDoc={srcDoc}
      sandbox={HTML_PREVIEW_SANDBOX}
      title="HTML preview"
      className="w-full h-full border-0"
    />
  );

  return (
    <div className="flex h-full flex-col">
      {truncated && <TruncatedBanner />}
      <div className="relative min-h-0 flex-1 overflow-hidden">
        <div className="h-full w-full" style={htmlPreviewZoomStyle(zoom)}>
          {preview}
        </div>
        <div
          role="status"
          data-testid="html-preview-zoom"
          className={
            zoomBadgeVisible
              ? "pointer-events-none absolute right-3 top-3 rounded-md border border-border bg-popover px-2 py-1 text-xs font-medium tabular-nums text-popover-foreground shadow-md"
              : "sr-only"
          }
        >
          {zoomBadgeVisible && (
            <>
              <span className="sr-only">Preview zoom </span>
              {formatHtmlPreviewZoom(zoom)}
            </>
          )}
        </div>
      </div>
      {floating &&
        !floating.awaitingReflow &&
        canComment &&
        createPortal(
          <button
            data-add-comment-btn
            type="button"
            className={`${selectionActionContainer ? "absolute" : "fixed"} z-50 ${ADD_COMMENT_BUTTON_CLASS_NAME}`}
            style={{ left: floating.x, top: floating.y, transform: "translateY(-100%)" }}
            onClick={() => {
              onSetActiveSelection({
                start_index: floating.start_index,
                end_index: floating.end_index,
                anchor_content: floating.anchor_content,
              });
              setFloating(null);
            }}
          >
            <MessageSquarePlusIcon className="size-3.5" />
            Add comment
          </button>,
          selectionActionContainer ?? getEmbedRoot() ?? document.body,
        )}
    </div>
  );
}
