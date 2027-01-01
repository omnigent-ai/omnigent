import { Button } from "@/components/ui/button";
import { useMarkFullscreenOverlayOpen } from "@/hooks/useMarkFullscreenOverlayOpen";
import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";
import type { ComponentProps, ReactNode, RefObject } from "react";
import {
  cloneElement,
  createContext,
  isValidElement,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { preloadMermaid } from "./mermaidPlugin";

// Streamdown portals fullscreen to document.body, outside the embed's scoped CSS.
export const MERMAID_NO_FULLSCREEN = { fullscreen: false } as const;

// Reproduced from Streamdown 2.5's own "View fullscreen" / "Exit fullscreen"
// glyphs so our button matches the download/copy icons in the same mermaid bar.
export const FullscreenIcon = (props: ComponentProps<"svg">) => (
  <svg fill="none" height={16} viewBox="0 0 16 16" width={16} {...props}>
    <path
      clipRule="evenodd"
      d="M1 5.25V6H2.5V5.25V2.5H5.25H6V1H5.25H2C1.44772 1 1 1.44772 1 2V5.25ZM5.25 14.9994H6V13.4994H5.25H2.5V10.7494V9.99939H1V10.7494V13.9994C1 14.5517 1.44772 14.9994 2 14.9994H5.25ZM15 10V10.75V14C15 14.5523 14.5523 15 14 15H10.75H10V13.5H10.75H13.5V10.75V10H15ZM10.75 1H10V2.5H10.75H13.5V5.25V6H15V5.25V2C15 1.44772 14.5523 1 14 1H10.75Z"
      fill="currentColor"
      fillRule="evenodd"
    />
  </svg>
);

export function isMermaidPre(children: ReactNode): boolean {
  return (
    isValidElement<{ className?: string }>(children) &&
    (children.props.className?.split(/\s+/).includes("language-mermaid") ?? false)
  );
}

// The rendered diagram is Mermaid's own <svg id="mermaid-…"> — scope to it so
// we don't clone a toolbar/zoom-control icon (all 16×16 <svg>s in the block).
const DIAGRAM_SVG = 'svg[id^="mermaid-"]';
export const PENDING_FULLSCREEN_MS = 3_000;

type MermaidFullscreen = {
  show: (svgMarkup: string | null) => void;
  // Counts every open and close, so a pending click can tell it was superseded.
  requests: number;
};
const MermaidFullscreenContext = createContext<MermaidFullscreen | null>(null);

// Holds the fullscreen view above its diagrams so it stays open when their blocks remount.
export function MermaidFullscreenScope({ children }: { children: ReactNode }) {
  const [view, setView] = useState({ svgMarkup: null as string | null, requests: 0 });
  const show = useCallback(
    (svgMarkup: string | null) =>
      setView((current) => ({ svgMarkup, requests: current.requests + 1 })),
    [],
  );
  const close = useCallback(() => show(null), [show]);
  const fullscreen = useMemo(() => ({ show, requests: view.requests }), [show, view.requests]);
  const { svgMarkup } = view;
  useMarkFullscreenOverlayOpen(svgMarkup != null);

  useEffect(() => {
    if (svgMarkup == null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") close();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [svgMarkup, close]);

  const overlay =
    svgMarkup != null
      ? createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-background/95 text-foreground backdrop-blur-sm"
            // Clicking the diagram must not dismiss it.
            onClick={(e) => {
              if (e.target === e.currentTarget) close();
            }}
            // Page-wide shortcuts (a pending question's keys) leave Escape to this view.
            data-fullscreen-overlay=""
            role="presentation"
          >
            <Button
              aria-label="Exit fullscreen"
              className="absolute right-4"
              style={{ top: "calc(var(--fullscreen-overlay-inset-top, 0px) + 1rem)" }}
              onClick={close}
              size="icon-sm"
              title="Exit fullscreen"
              type="button"
              variant="ghost"
            >
              <FullscreenIcon />
            </Button>
            <div
              className="flex size-full items-center justify-center p-8 [&>svg]:h-auto [&>svg]:max-h-full [&>svg]:w-auto [&>svg]:max-w-full"
              // The cloned SVG is Mermaid's own trusted, already-sanitized render.
              dangerouslySetInnerHTML={{ __html: svgMarkup }}
              onClick={(e) => {
                if (e.target === e.currentTarget) close();
              }}
              role="presentation"
            />
          </div>,
          getEmbedRoot() ?? document.body,
        )
      : null;

  return (
    <MermaidFullscreenContext.Provider value={fullscreen}>
      {children}
      {overlay}
    </MermaidFullscreenContext.Provider>
  );
}

// Reuse the sanitized inline SVG without rerunning Mermaid or copying toolbar icons.
function MermaidFullscreenButton({ blockRef }: { blockRef: RefObject<HTMLDivElement | null> }) {
  const fullscreen = useContext(MermaidFullscreenContext);
  const show = fullscreen?.show;
  // A click while the block is still drawing (as a remounted block redraws) opens once drawn,
  // unless another view opened or closed since.
  const [pendingSince, setPendingSince] = useState<number | null>(null);
  const waiting = pendingSince !== null && pendingSince === fullscreen?.requests;
  const openDrawn = useCallback(() => {
    const svg = blockRef.current?.querySelector(DIAGRAM_SVG);
    if (svg) show?.(svg.outerHTML);
    return svg != null;
  }, [blockRef, show]);
  const onDrawn = useCallback(() => {
    setPendingSince(null);
    openDrawn();
  }, [openDrawn]);
  useMermaidDrawn(blockRef, waiting ? onDrawn : undefined);
  // A diagram that draws much later must not open fullscreen on its own.
  useEffect(() => {
    if (!waiting) return;
    const timer = setTimeout(() => setPendingSince(null), PENDING_FULLSCREEN_MS);
    return () => clearTimeout(timer);
  }, [waiting]);

  return (
    <Button
      aria-label="View fullscreen"
      className="size-6 bg-sidebar/80 text-muted-foreground hover:bg-sidebar/80 hover:text-foreground dark:hover:bg-sidebar/80 supports-[backdrop-filter]:bg-sidebar/70 supports-[backdrop-filter]:backdrop-blur"
      onClick={() => setPendingSince(openDrawn() ? null : (fullscreen?.requests ?? null))}
      size="icon-sm"
      title="View fullscreen"
      type="button"
      variant="ghost"
    >
      <FullscreenIcon />
    </Button>
  );
}

// Mermaid's own <svg id="mermaid-…">, or the card that explains why it couldn't draw.
const DRAWN_DIAGRAM = `${DIAGRAM_SVG}, [data-testid="mermaid-error"]`;

/** Calls `onDrawn` once `ref` holds a drawn diagram or its error card. */
export function useMermaidDrawn(
  ref: RefObject<HTMLElement | null>,
  onDrawn: (() => void) | undefined,
) {
  useEffect(() => {
    const root = ref.current;
    if (!root || !onDrawn) return;
    if (root.querySelector(DRAWN_DIAGRAM)) {
      onDrawn();
      return;
    }
    const observer = new MutationObserver(() => {
      if (root.querySelector(DRAWN_DIAGRAM)) onDrawn();
    });
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [ref, onDrawn]);
}

// The .chat-mermaid rule reserves a slot beside Streamdown's download/copy toolbar.
export function MermaidBlock({
  block,
  className,
  onDrawn,
}: {
  block: ReactNode;
  className?: string;
  onDrawn?: () => void;
}) {
  const blockRef = useRef<HTMLDivElement>(null);
  useMermaidDrawn(blockRef, onDrawn);
  useEffect(() => {
    void preloadMermaid();
  }, []);
  const scoped = useContext(MermaidFullscreenContext) !== null;
  const content = (
    <div ref={blockRef} className={cn("chat-mermaid relative", className)}>
      {block}
      <div className="absolute top-2 right-2 z-20 flex items-center rounded-md border border-sidebar bg-sidebar/80 px-1.5 py-1 supports-[backdrop-filter]:bg-sidebar/70 supports-[backdrop-filter]:backdrop-blur">
        <MermaidFullscreenButton blockRef={blockRef} />
      </div>
    </div>
  );
  return scoped ? content : <MermaidFullscreenScope>{content}</MermaidFullscreenScope>;
}

function MermaidPre({ children }: ComponentProps<"pre">) {
  // Preserve Streamdown's default handling of ordinary code fences.
  const block = isValidElement(children)
    ? cloneElement(children, { "data-block": "true" } as Record<string, unknown>)
    : children;
  return isMermaidPre(children) ? <MermaidBlock block={block} /> : block;
}

// Keep the replacement toolbar and disabled native fullscreen together on every surface.
export const MERMAID_STREAMDOWN_PROPS = {
  components: { pre: MermaidPre },
  controls: { mermaid: MERMAID_NO_FULLSCREEN },
};
