// Visible tooltips for the Browser pane's toolbar: its buttons' native `title`s show late, small
// and cut off at the window's edge. One child of the row shows the app's tooltip for any labeled
// item in it, disabled ones too, above the row (the page's native view paints over anything below).

import { useEffect, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { getEmbedRoot } from "@/lib/host";

/** What a button does, past its name, keyed by its `aria-label`. */
const HINTS: Record<string, string> = {
  "Toggle DevTools": "Inspect this page's elements, console and network",
  "Import cookies from Chrome": "Sign in here with the session you already have in Chrome",
  "Annotate an element": "Point at an element and tell the agent what to change",
  "Draw on the page": "Mark up the page, then send the drawing to the agent",
};

/** Resting on a button this long shows its tooltip... */
export const OPEN_DELAY_MS = 400;
/** ...and moving to the next one within this long of the last closing shows its at once. */
export const SKIP_DELAY_MS = 300;

const ITEMS = "button[aria-label], a[aria-label]";

interface Shown {
  el: HTMLElement;
  rect: DOMRect;
  label: string;
  hint?: string;
}

/** A row item's tooltip: its name, and a hint (its own `title`, when that says more). */
function describe(el: HTMLElement, title: string | undefined): Omit<Shown, "el" | "rect"> | null {
  const label = el.getAttribute("aria-label")?.trim();
  if (!label) return null;
  const extra = title?.trim();
  const hint =
    HINTS[label] ??
    (extra && !label.toLowerCase().includes(extra.toLowerCase()) ? extra : undefined);
  return { label, ...(hint ? { hint } : {}) };
}

/** The row's labeled item under `(x, y)`: by its box, since a disabled one gets no pointer events. */
function itemAt(
  row: Element,
  x: number,
  y: number,
  target: EventTarget | null,
): HTMLElement | null {
  const direct = target instanceof Element ? target.closest<HTMLElement>(ITEMS) : null;
  // Not one moved into the More tools menu (BrowserToolbarOverflow), which is inert.
  if (direct && row.contains(direct) && !direct.closest("[inert]")) return direct;
  for (const el of row.querySelectorAll<HTMLElement>(ITEMS)) {
    if (el.closest("[hidden], [inert]")) continue;
    const box = el.getBoundingClientRect();
    if (box.width > 0 && x >= box.left && x <= box.right && y >= box.top && y <= box.bottom) {
      return el;
    }
  }
  return null;
}

/** One child of a browser toolbar row: the app's tooltips for the row's labeled buttons. */
export function BrowserToolbarTooltips() {
  const marker = useRef<HTMLSpanElement>(null);
  const [shown, setShown] = useState<Shown | null>(null);
  const hideRef = useRef<() => void>(() => setShown(null));

  useEffect(() => {
    const row = marker.current?.parentElement;
    if (!row) return;
    let hovered: HTMLElement | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let closedAt = -Infinity;
    let keyboard = false;
    // A hovered item's native tooltip would show too: its title is held here meanwhile.
    const titles = new Map<HTMLElement, string>();
    // The ones given an aria-description for it meanwhile.
    const described = new Set<HTMLElement>();

    const holdTitle = (el: HTMLElement) => {
      const title = el.getAttribute("title");
      if (title === null) return;
      titles.set(el, title);
      el.removeAttribute("title");
      // Still its accessible description, which a screen reader reads on focus.
      if (!el.hasAttribute("aria-description")) {
        el.setAttribute("aria-description", title);
        described.add(el);
      }
    };
    const giveTitleBack = (el: HTMLElement) => {
      const title = titles.get(el);
      titles.delete(el);
      if (described.delete(el)) el.removeAttribute("aria-description");
      // Unless the page set a new one meanwhile.
      if (title !== undefined && !el.hasAttribute("title")) el.setAttribute("title", title);
    };
    let visible = false;
    const show = (el: HTMLElement) => {
      // Moved into the More tools menu while it waited.
      if (el.closest("[inert]")) return;
      const about = describe(el, titles.get(el) ?? el.getAttribute("title") ?? undefined);
      visible = about !== null;
      setShown(about ? { el, rect: el.getBoundingClientRect(), ...about } : null);
    };
    const hide = () => {
      clearTimeout(timer);
      if (visible) closedAt = performance.now();
      visible = false;
      setShown(null);
    };
    hideRef.current = hide;
    const hoverOn = (el: HTMLElement | null, immediately = false) => {
      if (el === hovered) {
        // Keyboard focus on the button the pointer is waiting on: no more waiting.
        if (el && immediately && !visible) {
          clearTimeout(timer);
          show(el);
        }
        return;
      }
      if (hovered) giveTitleBack(hovered);
      hovered = el;
      // Moving on from a shown tooltip (or just after one closed) skips the wait.
      const warm = visible || performance.now() - closedAt < SKIP_DELAY_MS;
      hide();
      if (!el) return;
      holdTitle(el);
      if (immediately || warm) show(el);
      else timer = setTimeout(() => show(el), OPEN_DELAY_MS);
    };

    const onMove = (event: PointerEvent) => {
      if (event.pointerType === "touch") return;
      keyboard = false;
      hoverOn(itemAt(row, event.clientX, event.clientY, event.target));
    };
    const onLeave = () => hoverOn(null);
    // A press closes it, and it stays closed until the pointer moves to another item.
    const onDown = () => {
      keyboard = false;
      hide();
      closedAt = -Infinity;
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") hide();
      else keyboard = true;
    };
    // A keyboard focus shows the tooltip at once; a click's focus doesn't.
    const onFocus = (event: FocusEvent) => {
      const el = event.target instanceof Element ? event.target.closest<HTMLElement>(ITEMS) : null;
      if (keyboard && el && row.contains(el)) hoverOn(el, true);
    };
    const onBlur = () => {
      if (keyboard) hoverOn(null);
    };

    // The More tools menu taking the hovered button (BrowserToolbarOverflow makes it inert).
    const moved = new MutationObserver(() => {
      if (hovered?.closest("[inert]")) hoverOn(null);
    });
    moved.observe(row, { subtree: true, attributes: true, attributeFilter: ["inert"] });

    row.addEventListener("pointermove", onMove);
    row.addEventListener("pointerleave", onLeave);
    row.addEventListener("pointerdown", onDown);
    row.addEventListener("focusin", onFocus);
    row.addEventListener("focusout", onBlur);
    window.addEventListener("keydown", onKey, true);
    return () => {
      clearTimeout(timer);
      moved.disconnect();
      if (hovered) giveTitleBack(hovered);
      row.removeEventListener("pointermove", onMove);
      row.removeEventListener("pointerleave", onLeave);
      row.removeEventListener("pointerdown", onDown);
      row.removeEventListener("focusin", onFocus);
      row.removeEventListener("focusout", onBlur);
      window.removeEventListener("keydown", onKey, true);
    };
  }, []);

  // The tooltip's anchor: a box over the item, which the item's own events pass through.
  const anchor: CSSProperties | undefined = shown
    ? {
        left: shown.rect.left,
        top: shown.rect.top,
        width: shown.rect.width,
        height: shown.rect.height,
      }
    : undefined;
  return (
    <>
      <span ref={marker} hidden />
      {shown && (
        <TooltipProvider delayDuration={0}>
          <Tooltip
            open
            // Escape, or a press outside it (Radix's own dismissal).
            onOpenChange={(open) => {
              if (!open) hideRef.current();
            }}
          >
            {/* On the viewport's own layer: `fixed` inside the panel (which is transformed)
                would place it relative to the panel instead. */}
            {createPortal(
              <TooltipTrigger asChild>
                <span
                  aria-hidden
                  data-testid="browser-toolbar-tooltip-anchor"
                  className="pointer-events-none fixed"
                  style={anchor}
                />
              </TooltipTrigger>,
              getEmbedRoot() ?? document.body,
            )}
            {/* Solid in either theme: the dark theme's popover is translucent, and over a light
                page it shows through as grey. */}
            <TooltipContent
              side="top"
              sideOffset={4}
              collisionPadding={8}
              className="max-w-[calc(100vw-1rem)] dark:bg-background dark:text-foreground"
            >
              <span
                data-testid="browser-toolbar-tooltip-text"
                className="flex flex-wrap items-baseline gap-x-1.5"
              >
                <span className="font-medium">{shown.label}</span>
                {shown.hint && <span className="opacity-75">{shown.hint}</span>}
              </span>
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
      )}
    </>
  );
}
