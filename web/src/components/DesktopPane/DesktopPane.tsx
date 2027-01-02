import RFB from "@novnc/novnc";
import { Loader2Icon, Maximize2Icon, Minimize2Icon, ZoomInIcon, ZoomOutIcon } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { isDatabricksWorkspace, resolveWebSocketUrl } from "@/lib/host";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";
import { cn } from "@/lib/utils";
import { isHostKeyless, markHostKeyless } from "@/lib/sessionHost";

import { desktopAttachPath, desktopCloseState, type DesktopCloseKind } from "./desktopProtocol";
import { MAX_ZOOM, MIN_ZOOM } from "./desktopZoom";
import { useDesktopZoom } from "./useDesktopZoom";

type PaneState =
  | { kind: "connecting" }
  | { kind: "connected" }
  | { kind: Exclude<DesktopCloseKind, "retry" | "wrong-replica">; message: string };

// "native" uses the Fullscreen API; "overlay" fills the window where that API is missing.
type FullScreenMode = "off" | "native" | "overlay";

// Consecutive setups that end without a desktop before the pane stops redialing.
const MAX_SETUP_RETRIES = 3;
const XK_CONTROL_L = 0xffe3;
const XK_V = 0x76;

/** Put the local clipboard on the desktop's, then press Ctrl+V there. */
async function pasteIntoDesktop(session: RFB, current: () => RFB | null): Promise<void> {
  try {
    const text = await navigator.clipboard?.readText();
    if (text && current() === session) session.clipboardPasteFrom(text);
  } catch {
    // Clipboard read refused: the desktop pastes its own clipboard.
  }
  if (current() !== session) return;
  session.sendKey(XK_CONTROL_L, "ControlLeft", true);
  session.sendKey(XK_V, "KeyV");
  session.sendKey(XK_CONTROL_L, "ControlLeft", false);
}

function attachUrl(hostId: string, keyless: boolean): string {
  // Keyed to the replica holding the host's tunnel, like the Chrome browser pane.
  const unkeyed = isDatabricksWorkspace() && (keyless || isHostKeyless(hostId));
  const path = desktopAttachPath(hostId);
  return resolveWebSocketUrl(unkeyed ? path.split("?")[0]! : path, { unkeyed });
}

/**
 * The session host's VNC desktop, live and interactive, through the server's desktop
 * relay. noVNC negotiates RFB end to end; the pane owns the socket so it can read the
 * relay's close codes. Unmounting tears the stream down.
 */
export function DesktopPane({ hostId }: { hostId: string }) {
  const paneRef = useRef<HTMLDivElement>(null);
  const viewportRef = useRef<HTMLDivElement>(null);
  const screenRef = useRef<HTMLDivElement>(null);
  const rfbRef = useRef<RFB | null>(null);
  const [state, setState] = useState<PaneState>({ kind: "connecting" });
  const [attempt, setAttempt] = useState(0);
  const [fullScreen, setFullScreen] = useState<FullScreenMode>("off");
  const { view, spaceHeld, zoomIn, zoomOut, fit } = useDesktopZoom(viewportRef, rfbRef);

  const enterFullScreen = useCallback(() => {
    const pane = paneRef.current;
    const focusDesktop = () => rfbRef.current?.focus({ preventScroll: true });
    if (!pane || !document.fullscreenEnabled) {
      setFullScreen("overlay");
      focusDesktop();
      return;
    }
    pane.requestFullscreen().then(focusDesktop, () => {
      setFullScreen("overlay");
      focusDesktop();
    });
  }, []);

  const exitFullScreen = useCallback(() => {
    if (document.fullscreenElement) void document.exitFullscreen().catch(() => {});
    setFullScreen("off");
    rfbRef.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    const sync = () => {
      const native = document.fullscreenElement === paneRef.current;
      setFullScreen((mode) => (native ? "native" : mode === "native" ? "off" : mode));
    };
    document.addEventListener("fullscreenchange", sync);
    return () => document.removeEventListener("fullscreenchange", sync);
  }, []);

  useEffect(() => {
    if (fullScreen === "off") return;
    // In full screen Esc only exits; outside it Esc reaches the desktop as usual.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopImmediatePropagation();
      exitFullScreen();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [fullScreen, exitFullScreen]);

  useEffect(() => {
    const target = screenRef.current;
    if (!target) return;
    let disposed = false;
    let keyless = false;
    let failures = 0;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    // noVNC cancels the paste shortcut's keydown, so the browser never fires paste.
    const onKeyDown = (event: KeyboardEvent) => {
      const session = rfbRef.current;
      const shortcut = (event.ctrlKey || event.metaKey) && !event.altKey;
      if (!session || !shortcut || event.key.toLowerCase() !== "v") return;
      event.preventDefault();
      event.stopPropagation();
      void pasteIntoDesktop(session, () => rfbRef.current);
    };
    target.addEventListener("keydown", onKeyDown, true);

    const connect = () => {
      setState({ kind: "connecting" });
      const socket = new WebSocket(attachUrl(hostId, keyless));
      socket.binaryType = "arraybuffer";
      const session = new RFB(target, socket, { shared: true });
      session.scaleViewport = true;
      session.resizeSession = false;
      session.viewOnly = false;
      rfbRef.current = session;
      session.addEventListener("connect", () => {
        failures = 0;
        if (!disposed) setState({ kind: "connected" });
      });
      session.addEventListener("clipboard", (event) => {
        const text = (event as CustomEvent<{ text?: string }>).detail?.text;
        if (text) void navigator.clipboard?.writeText(text).catch(() => {});
      });
      socket.addEventListener("close", (event) => {
        if (disposed || rfbRef.current !== session) return;
        rfbRef.current = null;
        const closed = desktopCloseState(event.code, event.reason);
        if (closed.kind === "wrong-replica" && isDatabricksWorkspace() && !keyless) {
          keyless = true;
          markHostKeyless(hostId);
          connect();
          return;
        }
        if (closed.kind === "retry" || closed.kind === "wrong-replica") {
          failures += 1;
          if (failures >= MAX_SETUP_RETRIES) {
            setState({ kind: "disconnected", message: "Couldn't open the desktop." });
            return;
          }
          setState({ kind: "connecting" });
          retryTimer = setTimeout(connect, nextReconnectDelay(failures));
          return;
        }
        setState({ kind: closed.kind, message: closed.message });
      });
    };

    connect();
    return () => {
      disposed = true;
      clearTimeout(retryTimer);
      target.removeEventListener("keydown", onKeyDown, true);
      rfbRef.current?.disconnect();
      rfbRef.current = null;
    };
  }, [hostId, attempt]);

  return (
    <div
      ref={paneRef}
      className={cn(
        "relative flex min-h-0 flex-1 flex-col bg-black",
        fullScreen === "overlay" && "fixed inset-0 z-50",
      )}
      data-testid="desktop-pane"
      data-full-screen={fullScreen}
    >
      {/* noVNC fits the remote screen to the zoomed render, so its pointer mapping stays exact. */}
      <div
        ref={viewportRef}
        className={cn(
          "relative min-h-0 flex-1 overflow-hidden",
          spaceHeld && "cursor-grab [&_canvas]:cursor-grab!",
        )}
        data-testid="desktop-pane-viewport"
      >
        <div
          ref={screenRef}
          className="absolute top-0 left-0"
          style={{
            width: `${view.zoom * 100}%`,
            height: `${view.zoom * 100}%`,
            transform: `translate(${-view.x}px, ${-view.y}px)`,
          }}
          data-testid="desktop-pane-screen"
        />
      </div>
      {state.kind === "connected" && (
        <div className="absolute top-2 right-2 flex items-center gap-1 opacity-60 hover:opacity-100 focus-within:opacity-100">
          <Button
            type="button"
            variant="secondary"
            size="icon-sm"
            className="shadow-sm"
            aria-label="Zoom out"
            title="Zoom out"
            disabled={view.zoom <= MIN_ZOOM}
            onClick={zoomOut}
            componentId="desktop.pane.zoom-out"
          >
            <ZoomOutIcon aria-hidden />
          </Button>
          {view.zoom > MIN_ZOOM && (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="h-7 px-2 tabular-nums shadow-sm"
              aria-label="Fit to pane"
              title="Fit to pane (pinch, Ctrl+scroll to zoom; Space+drag to pan)"
              onClick={fit}
              componentId="desktop.pane.zoom-fit"
            >
              {Math.round(view.zoom * 100)}%
            </Button>
          )}
          <Button
            type="button"
            variant="secondary"
            size="icon-sm"
            className="shadow-sm"
            aria-label="Zoom in"
            title="Zoom in (pinch, Ctrl+scroll)"
            disabled={view.zoom >= MAX_ZOOM}
            onClick={zoomIn}
            componentId="desktop.pane.zoom-in"
          >
            <ZoomInIcon aria-hidden />
          </Button>
          <Button
            type="button"
            variant="secondary"
            size="icon-sm"
            className="shadow-sm"
            aria-label={fullScreen === "off" ? "Full screen" : "Exit full screen (Esc)"}
            title={fullScreen === "off" ? "Full screen" : "Exit full screen (Esc)"}
            onClick={fullScreen === "off" ? enterFullScreen : exitFullScreen}
            componentId="desktop.pane.full-screen"
          >
            {fullScreen === "off" ? <Maximize2Icon aria-hidden /> : <Minimize2Icon aria-hidden />}
          </Button>
        </div>
      )}
      {state.kind !== "connected" && (
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-background/90 text-sm text-muted-foreground">
          {state.kind === "connecting" ? (
            <span className="flex items-center gap-2">
              <Loader2Icon className="size-4 animate-spin" aria-hidden />
              Connecting to the desktop…
            </span>
          ) : (
            <>
              <span>{state.message}</span>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => setAttempt((count) => count + 1)}
                componentId="desktop.pane.reconnect"
              >
                Reconnect
              </Button>
            </>
          )}
        </div>
      )}
    </div>
  );
}
