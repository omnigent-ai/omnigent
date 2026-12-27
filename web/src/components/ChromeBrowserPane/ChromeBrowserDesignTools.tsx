// Annotate and Draw for the Chrome browser tab, whose page is frames: the Browser pane's layers,
// in the app's own document. Draw's is over a still of the frame shown when Draw opened; the
// still is what's marked up and sent, so a page that changes meanwhile doesn't move under the
// marks. Annotate's is over the live frame, and the host says what's on the page beneath it.
import { MousePointerClickIcon, PencilLineIcon } from "lucide-react";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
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
import { AnnotateLayer, DrawLayer } from "@/components/BrowserPane/designTools/toolLayers";
import { Separator } from "@/components/ui/separator";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { cn } from "@/lib/utils";
import type { ChromeBrowserDesignChannel } from "./chromeBrowserDesignChannel";
import {
  chromeBrowserDesignPlatform,
  copyFrame,
  fitFrame,
  scaleShapes,
  type LivePage,
} from "./chromeBrowserDesignPlatform";

const NO_FRAME_TO_DRAW = "Draw can open once the page is on screen.";
const PAGE_CHANGED = "The page changed, so the tool closed.";
/** How long the page may be away (a quick reconnect) before a tool closes. */
export const PAGE_AWAY_GRACE_MS = 1_500;

export interface ChromeBrowserDesignToolsProps {
  /** The design tools' tab for this browser (chromeBrowserDrawing.ts). */
  tabId: string;
  url: string;
  /** Which page is shown (its tab and address); a tool closes when it changes. */
  page: string;
  /** The canvas the page's frames are painted on, centered in `stage`. */
  frame: RefObject<HTMLCanvasElement | null>;
  stage: RefObject<HTMLElement | null>;
  /** The page's size in CSS pixels, as the frames say; the frame is shown at its shape. */
  pageSize?: { width: number; height: number };
  /** The host's answers about the page; Annotate is offered only while it gives them. */
  design?: ChromeBrowserDesignChannel | null;
  /** The live page is on screen, nothing covering it; a tool closes soon after it isn't. */
  usable: boolean;
  /** The pane is shown; a tool closes at once when it isn't. Default true. */
  active?: boolean;
}

const NO_PAGE_SIZE = { width: 0, height: 0 };
const noSubscribe = () => () => {};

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

/** The Annotate and Draw toolbar buttons for the Chrome browser tab, and the open tool. */
export function ChromeBrowserDesignTools({
  tabId,
  url,
  page,
  frame,
  stage,
  pageSize = NO_PAGE_SIZE,
  design = null,
  usable,
  active = true,
}: ChromeBrowserDesignToolsProps) {
  const { tool, session, phase } = useTabTools(tabId);
  const open = tool === "draw";
  const annotating = tool === "annotate";
  // An older host doesn't say what's on its page, so it gets no Annotate.
  const canAnnotate = useSyncExternalStore(
    design?.subscribe ?? noSubscribe,
    () => design?.supports("hit_test") ?? false,
  );
  // The frame as it was when Draw opened, and the page it showed. Also in a ref, set as Draw
  // opens: the platform reads it, and an opening without one closes.
  const [still, setStill] = useState<FrameShown | null>(null);
  const stillRef = useRef<FrameShown | null>(null);
  // The page shown when Annotate opened.
  const [annotatedPage, setAnnotatedPage] = useState<string | null>(null);
  const [notice, setNotice] = useToolNotice(tabId);
  // Nothing shows while the pane is hidden, notices included: they'd float over the app.
  const toolShown = (open && still !== null) || annotating;
  const mode = !active ? null : toolShown ? "tool" : notice !== null ? "notice" : null;
  const stageRect = useClientRect(stage, mode !== null);
  let rect: LayerRect | null = null;
  if (mode === "tool" && stageRect) {
    if (open && still) rect = fitFrame(stageRect, still.image);
    else if (annotating && pageSize.width > 0) rect = fitFrame(stageRect, pageSize);
  }
  // Where Annotate's live page is, for the platform, which reads it as the layer asks.
  const liveRef = useRef<LivePage | null>(null);
  useLayoutEffect(() => {
    liveRef.current = annotating && rect ? { frame: frame.current, rect, page: pageSize } : null;
  });
  // The width the marks were drawn at; they're scaled with the still when it's resized.
  const marksWidthRef = useRef<number | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  // Esc is the open tool's only while focus is in it, so elsewhere it stays the app's (lib/hotkeys.ts).
  const [focused, setFocused] = useState(false);

  useLayoutEffect(
    () =>
      setTabDesignPlatform(
        tabId,
        chromeBrowserDesignPlatform(
          () => {
            const image = stillRef.current?.image;
            const width = marksWidthRef.current;
            if (!image || !width) return null;
            return { image, viewport: { width, height: (width * image.height) / image.width } };
          },
          () => liveRef.current,
          design,
        ),
      ),
    [tabId, design],
  );

  useEffect(() => {
    marksWidthRef.current = null;
    if (open && !stillRef.current) closeTool(tabId);
    if (open) return;
    stillRef.current = null;
    setStill(null);
    if (!annotating) setFocused(false);
  }, [open, annotating, session, tabId]);
  // A host that no longer answers (the stream came back from an older one) can't keep Annotate.
  useEffect(() => {
    if (annotating && !canAnnotate) closeTool(tabId);
  }, [annotating, canAnnotate, tabId]);
  // A hidden pane, or one squeezed to nothing, closes the tool at once: nothing there can be seen.
  const roomless = rect !== null && (rect.width < 1 || rect.height < 1);
  useEffect(() => {
    if (!active || roomless) closeTool(tabId);
  }, [active, roomless, tabId]);
  // The page went (the stream dropped, a card or another browser action covers it): the tool
  // closes, as the Browser pane's does, unless it's back within a quick reconnect.
  const toolOpen = tool !== null;
  useEffect(() => {
    if (!toolOpen || usable) return;
    const timer = setTimeout(() => closeTool(tabId), PAGE_AWAY_GRACE_MS);
    return () => clearTimeout(timer);
  }, [toolOpen, usable, tabId]);
  useEffect(() => () => closeTool(tabId), [tabId]);

  // Keep the marks on the still: resizing the pane rescales it, and them with it. The layer
  // has already put down what was still being drawn, at the old size. While a send holds the
  // marks, the rescale waits for them to be editable again (the send may fail).
  const width = open ? rect?.width : undefined;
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

  // The page shown changed under the still, or under Annotate's pick (an agent navigated, the
  // tab closed or switched elsewhere): the tool closes, as the Browser pane's does when its
  // page navigates.
  const openedOn = open ? still?.page : annotating ? annotatedPage : undefined;
  useEffect(() => {
    if (!toolOpen || openedOn === undefined || openedOn === null || page === openedOn) return;
    closeTool(tabId);
    setNotice(PAGE_CHANGED);
  }, [toolOpen, openedOn, page, tabId, setNotice]);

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
  const toggleAnnotate = () => {
    if (annotating) {
      closeTool(tabId);
      return;
    }
    setAnnotatedPage(page);
    openTool(tabId, "annotate");
  };

  // A press on the tool (not a field or button) keeps focus in it, so Esc then closes it.
  const holdFocus = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!(event.target instanceof Element) || event.target.closest(CONTROLS)) return;
    rootRef.current?.focus({ preventScroll: true });
    // The tool owns Esc again even when focus never left it (a press elsewhere on a control that
    // keeps focus where it is gave Esc back, and focusing the root again fires no focus event).
    setFocused(true);
  };
  // The tool owns Esc while focus is in it, or was left on the page's body by a field it took
  // away (words placed or cancelled). Focus going anywhere else gives Esc back to the app.
  useEffect(() => {
    if (!toolOpen || !focused) return;
    const inTool = (target: EventTarget | null) =>
      target instanceof Node && !!rootRef.current?.contains(target);
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (isImeCompositionKeyEvent({ nativeEvent: event })) return;
      if (event.target !== document.body && !inTool(event.target)) return;
      event.preventDefault();
      closeTool(tabId);
    };
    // Focus going elsewhere, or a press elsewhere (even on something that takes no focus).
    const leftTool = (event: Event) => {
      if (!inTool(event.target)) setFocused(false);
    };
    window.addEventListener("keydown", escape);
    window.addEventListener("focusin", leftTool);
    window.addEventListener("pointerdown", leftTool, true);
    return () => {
      window.removeEventListener("keydown", escape);
      window.removeEventListener("focusin", leftTool);
      window.removeEventListener("pointerdown", leftTool, true);
    };
  }, [toolOpen, focused, tabId]);

  return (
    <div role="group" aria-label="Design tools" className="flex items-center gap-0.5">
      <Separator
        orientation="vertical"
        className="mx-1 h-3.5 bg-border-strong data-vertical:self-center"
      />
      {canAnnotate && (
        <ToolButton
          label="Annotate an element"
          icon={MousePointerClickIcon}
          active={annotating}
          disabled={!annotating && !usable}
          onClick={toggleAnnotate}
          onEscape={() => closeTool(tabId)}
        />
      )}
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
            data-escape-owner={toolOpen && focused ? "" : undefined}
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
            {rect && open && still && (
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
            {rect && annotating && (
              <AnnotateLayer
                key={session}
                tabId={tabId}
                url={url}
                rect={rect}
                onNotice={setNotice}
              />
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
