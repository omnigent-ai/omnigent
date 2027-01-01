import { Button } from "@/components/ui/button";
import { useMarkFullscreenOverlayOpen } from "@/hooks/useMarkFullscreenOverlayOpen";
import { getEmbedRoot } from "@/lib/host";
import { cn } from "@/lib/utils";
import type { ComponentProps, ReactNode, RefObject } from "react";
import { cloneElement, isValidElement, useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { preloadMermaid } from "./mermaidPlugin";

// Streamdown portals fullscreen to document.body, outside the embed's scoped CSS.
export const MERMAID_NO_FULLSCREEN = { fullscreen: false } as const;

// Mermaid's own rendered <svg id="mermaid-…">, not a toolbar or zoom-control icon.
const DIAGRAM_SVG = 'svg[id^="mermaid-"]';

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

// Reuse the sanitized inline SVG without rerunning Mermaid or copying toolbar icons.
// The open view is a snapshot, so it stays open while the trigger hides during a redraw.
function MermaidFullscreen({
  blockRef,
  hasDiagram,
}: {
  blockRef: RefObject<HTMLDivElement | null>;
  hasDiagram: boolean;
}) {
  const [svgMarkup, setSvgMarkup] = useState<string | null>(null);
  const close = useCallback(() => setSvgMarkup(null), []);
  useMarkFullscreenOverlayOpen(svgMarkup != null);

  const openFullscreen = useCallback(() => {
    const svg = blockRef.current?.querySelector(DIAGRAM_SVG);
    setSvgMarkup(svg ? svg.outerHTML : null);
  }, [blockRef]);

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
    <>
      {hasDiagram && (
        <div className="absolute top-2 right-2 z-20 flex items-center rounded-md border border-sidebar bg-sidebar/80 px-1.5 py-1 supports-[backdrop-filter]:bg-sidebar/70 supports-[backdrop-filter]:backdrop-blur">
          <Button
            aria-label="View fullscreen"
            className="size-6 bg-sidebar/80 text-muted-foreground hover:bg-sidebar/80 hover:text-foreground dark:hover:bg-sidebar/80 supports-[backdrop-filter]:bg-sidebar/70 supports-[backdrop-filter]:backdrop-blur"
            onClick={openFullscreen}
            size="icon-sm"
            title="View fullscreen"
            type="button"
            variant="ghost"
          >
            <FullscreenIcon />
          </Button>
        </div>
      )}
      {overlay}
    </>
  );
}

// Mermaid's own <svg id="mermaid-…">, or the card that explains why it couldn't draw.
const DRAWN_DIAGRAM = `${DIAGRAM_SVG}, [data-testid="mermaid-error"]`;

/** Whether `ref` holds a diagram to enlarge, rather than its loading state or error card. */
function useHasDiagram(ref: RefObject<HTMLElement | null>): boolean {
  const [hasDiagram, setHasDiagram] = useState(false);
  useEffect(() => {
    const root = ref.current;
    if (!root) return;
    const check = () => setHasDiagram(root.querySelector(DIAGRAM_SVG) !== null);
    check();
    const observer = new MutationObserver(check);
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [ref]);
  return hasDiagram;
}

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
  const hasDiagram = useHasDiagram(blockRef);
  useEffect(() => {
    void preloadMermaid();
  }, []);
  return (
    <div
      ref={blockRef}
      className={cn("chat-mermaid relative", className)}
      data-has-diagram={hasDiagram || undefined}
    >
      {block}
      <MermaidFullscreen blockRef={blockRef} hasDiagram={hasDiagram} />
    </div>
  );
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
