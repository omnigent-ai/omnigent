// Draw for the Chrome browser tab, whose page is frames: the Browser pane's Draw layer, in the
// app's own document, over a still of the frame shown when Draw opened. The still is what's
// marked up and sent, so a page that changes meanwhile doesn't move under the marks.
import { PencilLineIcon } from "lucide-react";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
} from "react";
import { createPortal } from "react-dom";
import { setTabDesignPlatform } from "@/components/BrowserPane/designTools/core/designPlatform";
import {
  closeTool,
  editDrafts,
  openTool,
  useTabTools,
} from "@/components/BrowserPane/designTools/core/designToolsStore";
import {
  LAYER_Z,
  Notice,
  ToolButton,
  type LayerRect,
} from "@/components/BrowserPane/designTools/layerParts";
import { useToolNotice } from "@/components/BrowserPane/designTools/outboxNotices";
import { DrawLayer } from "@/components/BrowserPane/designTools/toolLayers";
import { Separator } from "@/components/ui/separator";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { cn } from "@/lib/utils";
import {
  chromeBrowserDrawPlatform,
  copyFrame,
  fitFrame,
  scaleShapes,
} from "./chromeBrowserDrawPlatform";

const NO_FRAME_TO_DRAW = "Draw can open once the page is on screen.";
const PAGE_CHANGED = "The page changed, so the tool closed.";
/** How long the page may be away (a quick reconnect) before Draw closes. */
export const PAGE_AWAY_GRACE_MS = 1_500;

export interface ChromeBrowserDrawToolsProps {
  /** The design tools' tab for this browser (chromeBrowserDrawing.ts). */
  tabId: string;
  url: string;
  /** Which page is shown (its tab and address); Draw closes when it changes. */
  page: string;
  /** The canvas the page's frames are painted on, centered in `stage`. */
  frame: RefObject<HTMLCanvasElement | null>;
  stage: RefObject<HTMLElement | null>;
  /** The live page is on screen, nothing covering it; Draw closes soon after it isn't. */
  usable: boolean;
  /** The pane is shown; Draw closes at once when it isn't. Default true. */
  active?: boolean;
}

interface FrameShown {
  image: HTMLCanvasElement;
  url: string;
  page: string;
}

function sameRect(a: LayerRect | null, b: LayerRect): boolean {
  return (
    !!a && a.left === b.left && a.top === b.top && a.width === b.width && a.height === b.height
  );
}

/** `element`'s box in the window while `enabled`, kept up to date; else null. */
function useClientRect(element: RefObject<HTMLElement | null>, enabled: boolean): LayerRect | null {
  const [rect, setRect] = useState<LayerRect | null>(null);
  useLayoutEffect(() => {
    const target = enabled ? element.current : null;
    if (!target) {
      setRect(null);
      return;
    }
    const measure = () => {
      const { left, top, width, height } = target.getBoundingClientRect();
      const next = { left, top, width, height };
      setRect((current) => (sameRect(current, next) ? current : next));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(target);
    window.addEventListener("resize", measure);
    // Any scroll that moves the pane, wherever it is.
    window.addEventListener("scroll", measure, true);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [element, enabled]);
  return rect;
}

const CONTROLS = "input, textarea, button, select, [contenteditable]";

/** The Draw toolbar button for the Chrome browser tab, and Draw over its page while open. */
export function ChromeBrowserDrawTools({
  tabId,
  url,
  page,
  frame,
  stage,
  usable,
  active = true,
}: ChromeBrowserDrawToolsProps) {
  const { tool, session, phase } = useTabTools(tabId);
  const open = tool === "draw";
  // The frame as it was when Draw opened, and the page it showed. Also in a ref, set as Draw
  // opens: the platform reads it, and an opening without one closes.
  const [still, setStill] = useState<FrameShown | null>(null);
  const stillRef = useRef<FrameShown | null>(null);
  const [notice, setNotice] = useToolNotice(tabId);
  // Nothing shows while the pane is hidden, notices included: they'd float over the app.
  const mode = !active ? null : open && still ? "tool" : notice !== null ? "notice" : null;
  const stageRect = useClientRect(stage, mode !== null);
  const rect = mode === "tool" && still && stageRect ? fitFrame(stageRect, still.image) : null;
  // The width the marks were drawn at; they're scaled with the still when it's resized.
  const marksWidthRef = useRef<number | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  // Esc is Draw's only while focus is in it, so elsewhere it stays the app's (lib/hotkeys.ts).
  const [focused, setFocused] = useState(false);

  useLayoutEffect(
    () =>
      setTabDesignPlatform(
        tabId,
        chromeBrowserDrawPlatform(() => {
          const image = stillRef.current?.image;
          const width = marksWidthRef.current;
          if (!image || !width) return null;
          return { image, viewport: { width, height: (width * image.height) / image.width } };
        }),
      ),
    [tabId],
  );

  useEffect(() => {
    marksWidthRef.current = null;
    if (open && !stillRef.current) closeTool(tabId);
    if (open) return;
    stillRef.current = null;
    setStill(null);
    setFocused(false);
  }, [open, session, tabId]);
  // A hidden pane, or one squeezed to nothing, closes Draw at once: nothing there can be seen.
  const roomless = rect !== null && (rect.width < 1 || rect.height < 1);
  useEffect(() => {
    if (!active || roomless) closeTool(tabId);
  }, [active, roomless, tabId]);
  // The page went (the stream dropped, a card or another browser action covers it): Draw
  // closes, as the Browser pane's does, unless it's back within a quick reconnect.
  useEffect(() => {
    if (!open || usable) return;
    const timer = setTimeout(() => closeTool(tabId), PAGE_AWAY_GRACE_MS);
    return () => clearTimeout(timer);
  }, [open, usable, tabId]);
  useEffect(() => () => closeTool(tabId), [tabId]);

  // Keep the marks on the still: resizing the pane rescales it, and them with it. The layer
  // has already put down what was still being drawn, at the old size. While a send holds the
  // marks, the rescale waits for them to be editable again (the send may fail).
  const width = rect?.width;
  useEffect(() => {
    if (width === undefined || width < 1) return;
    const from = marksWidthRef.current;
    if (from === null || from === width) {
      marksWidthRef.current = width;
      return;
    }
    if (editDrafts(tabId, (all) => ({ shapes: scaleShapes(all.shapes, width / from) }))) {
      marksWidthRef.current = width;
    }
  }, [width, tabId, phase]);

  // The page shown changed under the still (an agent navigated, the tab closed or switched
  // elsewhere): Draw closes, as the Browser pane's does when its page navigates.
  const openedOn = still?.page;
  useEffect(() => {
    if (!open || openedOn === undefined || page === openedOn) return;
    closeTool(tabId);
    setNotice(PAGE_CHANGED);
  }, [open, openedOn, page, tabId, setNotice]);

  const toggle = () => {
    if (open) {
      closeTool(tabId);
      return;
    }
    const image = copyFrame(frame.current);
    if (!image) {
      setNotice(NO_FRAME_TO_DRAW);
      return;
    }
    stillRef.current = { image, url, page };
    setStill(stillRef.current);
    openTool(tabId, "draw");
  };

  // A press on the still (not a field or button) keeps focus in Draw, so Esc then closes it.
  const holdFocus = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!(event.target instanceof Element) || event.target.closest(CONTROLS)) return;
    rootRef.current?.focus({ preventScroll: true });
    // Draw owns Esc again even when focus never left it (a press elsewhere on a control that
    // keeps focus where it is gave Esc back, and focusing the root again fires no focus event).
    setFocused(true);
  };
  // Draw owns Esc while focus is in it, or was left on the page's body by a field Draw took
  // away (words placed or cancelled). Focus going anywhere else gives Esc back to the app.
  useEffect(() => {
    if (!open || !focused) return;
    const inDraw = (target: EventTarget | null) =>
      target instanceof Node && !!rootRef.current?.contains(target);
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (isImeCompositionKeyEvent({ nativeEvent: event })) return;
      if (event.target !== document.body && !inDraw(event.target)) return;
      event.preventDefault();
      closeTool(tabId);
    };
    // Focus going elsewhere, or a press elsewhere (even on something that takes no focus).
    const leftDraw = (event: Event) => {
      if (!inDraw(event.target)) setFocused(false);
    };
    window.addEventListener("keydown", escape);
    window.addEventListener("focusin", leftDraw);
    window.addEventListener("pointerdown", leftDraw, true);
    return () => {
      window.removeEventListener("keydown", escape);
      window.removeEventListener("focusin", leftDraw);
      window.removeEventListener("pointerdown", leftDraw, true);
    };
  }, [open, focused, tabId]);

  return (
    <div role="group" aria-label="Design tools" className="flex items-center gap-0.5">
      <Separator
        orientation="vertical"
        className="mx-1 h-3.5 bg-border-strong data-vertical:self-center"
      />
      <ToolButton
        label="Draw on the page"
        icon={PencilLineIcon}
        active={open}
        disabled={!open && !usable}
        onClick={toggle}
        onEscape={() => closeTool(tabId)}
      />
      {mode !== null &&
        createPortal(
          <div
            ref={rootRef}
            tabIndex={-1}
            className="outline-none"
            data-testid="chrome-browser-draw"
            data-escape-owner={open && focused ? "" : undefined}
            onFocus={() => setFocused(true)}
            onBlur={(event) => {
              const next = event.relatedTarget;
              if (next instanceof Node && rootRef.current?.contains(next)) return;
              // A field still on the page lost focus to a click away; a removed one didn't.
              const left = event.target;
              queueMicrotask(() => {
                if (left.isConnected) setFocused(false);
              });
            }}
            onPointerDownCapture={holdFocus}
          >
            {rect && still && (
              <>
                <FrameStillBackdrop image={still.image} rect={rect} />
                <DrawLayer
                  key={session}
                  tabId={tabId}
                  url={still.url}
                  rect={rect}
                  onNotice={setNotice}
                />
              </>
            )}
            {notice && <Notice rect={rect ?? stageRect}>{notice}</Notice>}
          </div>,
          document.body,
        )}
    </div>
  );
}

/** The still Draw marks up, where the live frame was. */
function FrameStillBackdrop({ image, rect }: { image: HTMLCanvasElement; rect: LayerRect }) {
  const ref = useRef<HTMLCanvasElement | null>(null);
  useLayoutEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    canvas.width = image.width;
    canvas.height = image.height;
    canvas.getContext("2d")?.drawImage(image, 0, 0);
  }, [image]);
  return (
    <canvas
      ref={ref}
      aria-hidden
      data-testid="frame-still"
      className={cn(LAYER_Z, "pointer-events-none fixed")}
      style={{ left: rect.left, top: rect.top, width: rect.width, height: rect.height }}
    />
  );
}
