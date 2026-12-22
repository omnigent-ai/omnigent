// When the Browser pane is narrow, the toolbar's tools (DevTools, Import cookies from Chrome, the
// design tools) move into a More tools menu so the address bar keeps room. Each stays laid out
// (1px, clipped, inert: the design tools' Escape needs theirs on screen); the menu runs its button.

import { CheckIcon, ChevronDownIcon } from "lucide-react";
import { Fragment, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { SuppressBrowserView } from "@/hooks/useSuppressBrowserView";
import { getEmbedRoot } from "@/lib/host";

/** Below this, the address bar is too narrow to read a URL: the tools move to the menu... */
export const MIN_ADDRESS_WIDTH = 180;
/** ...and come back once it would have this much more than that with them in the row. */
const ROOM_TO_SPARE = 16;

/** Marks this component's own nodes, which never move into the menu. */
const OWN = "data-browser-toolbar-own";
const ITEMS = "button[aria-label], a[aria-label]";

/** Out of the row, but still laid out, as a 1px clipped box nothing can reach. */
const COLLAPSED: Record<string, string> = {
  position: "absolute",
  width: "1px",
  height: "1px",
  overflow: "hidden",
  "clip-path": "inset(50%)",
  "pointer-events": "none",
};

/** The row's children after its address bar that can move: not hidden, not this component's. */
function movable(row: Element): HTMLElement[] {
  const address = row.querySelector(":scope > input");
  if (!address) return [];
  const after: HTMLElement[] = [];
  for (let el = address.nextElementSibling; el; el = el.nextElementSibling) {
    if (el instanceof HTMLElement && !el.hasAttribute(OWN) && !el.hidden) after.push(el);
  }
  return after;
}

const widthOf = (el: Element) => el.getBoundingClientRect().width;
const gapOf = (row: Element) => Number.parseFloat(getComputedStyle(row).columnGap) || 0;

/** Each moved item's inline style before it moved, to put back. */
const before = new WeakMap<HTMLElement, string | null>();

function collapse(el: HTMLElement) {
  if (before.has(el)) return;
  before.set(el, el.getAttribute("style"));
  for (const [name, value] of Object.entries(COLLAPSED)) {
    el.style.setProperty(name, value, "important");
  }
  el.setAttribute("inert", "");
}

function restore(el: HTMLElement) {
  if (!before.has(el)) return;
  const style = before.get(el);
  before.delete(el);
  if (style === null || style === undefined) el.removeAttribute("style");
  else el.setAttribute("style", style);
  el.removeAttribute("inert");
}

interface Entry {
  el: HTMLElement;
  label: string;
  disabled: boolean;
  /** A toggle's state (`aria-pressed`), or undefined for a plain action. */
  pressed?: boolean;
  /** The first item of a new group (the design tools): a separator goes before it. */
  newGroup: boolean;
}

function entriesOf(items: HTMLElement[]): Entry[] {
  const entries: Entry[] = [];
  items.forEach((item, index) => {
    const buttons = item.matches(ITEMS) ? [item] : [...item.querySelectorAll<HTMLElement>(ITEMS)];
    buttons.forEach((el, at) => {
      if (el.closest("[hidden]")) return;
      const pressed = el.getAttribute("aria-pressed");
      entries.push({
        el,
        label: el.getAttribute("aria-label") ?? "",
        disabled:
          (el as HTMLButtonElement).disabled === true ||
          el.getAttribute("aria-disabled") === "true",
        ...(pressed === null ? {} : { pressed: pressed === "true" }),
        newGroup: index > 0 && at === 0 && item !== el,
      });
    });
  });
  return entries;
}

/** The row's own icon for an item, copied beside its name. */
function ItemIcon({ source }: { source: HTMLElement }) {
  const box = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const icon = source.querySelector("svg");
    if (!box.current || !icon) return;
    box.current.replaceChildren(icon.cloneNode(true));
  }, [source]);
  return <span ref={box} aria-hidden className="flex size-4 items-center justify-center" />;
}

// The page is a native view over the app, so the menu hides it while open; a still of the page
// (electron/src/freezeFrame.js) stands in its place meanwhile.

/** A still of the page, and where it goes: the page's view, in this page's CSS pixels. */
interface Still {
  png: string;
  rect: { x: number; y: number; width: number; height: number };
  /** The image's height over its width (docked DevTools take the rest of the view). */
  aspect: number;
}

/** The longest the menu waits for the page's still before it opens without one. */
const STILL_WAIT_MS = 2000;

/** How long the still stays after the menu closes, while the page view comes back. */
const STILL_LINGER_MS = 150;

type DesignToolsBridge = (args: Record<string, unknown>) => Promise<unknown>;

/** A still of the row's page from the desktop app, or null (an older app, or no page). */
async function stillOf(row: Element): Promise<Still | null> {
  const bridge = (
    window as unknown as { omnigentDesktop?: { browserDesignTools?: DesignToolsBridge } }
  ).omnigentDesktop?.browserDesignTools;
  const conversationId = row
    .closest("[data-browser-pane-conversation]")
    ?.getAttribute("data-browser-pane-conversation");
  if (!bridge || !conversationId) return null;
  try {
    const answer = (await bridge({ op: "freezeFrame", conversationId })) as
      (Partial<Still> & { ok?: boolean }) | null;
    const { png, rect, aspect } = answer ?? {};
    if (!answer?.ok || typeof png !== "string" || !png.startsWith("data:image/png")) return null;
    if (!rect || typeof aspect !== "number" || !(aspect > 0)) return null;
    const box = [rect.x, rect.y, rect.width, rect.height];
    if (!box.every((value) => typeof value === "number" && Number.isFinite(value))) return null;
    // Decoded before it shows, so the page isn't hidden behind an image still loading.
    const image = new Image();
    image.src = png;
    await image.decode?.().catch(() => undefined);
    return { png, rect, aspect };
  } catch {
    return null;
  }
}

/**
 * A desktop app whose page view can't be hidden (shells from before browserSetSuppressed):
 * it would cover the menu, so the tools stay in the row there.
 */
function pageCoversMenu(): boolean {
  const bridge = (window as unknown as { omnigentDesktop?: Record<string, unknown> })
    .omnigentDesktop;
  return !!bridge && typeof bridge.browserSetSuppressed !== "function";
}

/** Run the row's own item, letting it be reached for the moment it takes. */
function run(el: HTMLElement) {
  const row = el.closest("[inert]");
  row?.removeAttribute("inert");
  try {
    el.click();
  } finally {
    row?.setAttribute("inert", "");
  }
}

/** One child of a browser toolbar row: its More tools menu, when the row is narrow. */
export function BrowserToolbarOverflow({ active = true }: { active?: boolean }) {
  const own = useRef<HTMLDivElement>(null);
  const [moved, setMoved] = useState<HTMLElement[]>([]);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [open, setOpen] = useState(false);
  const [still, setStill] = useState<Still | null>(null);
  const opening = useRef(false);
  // Moves on whenever an opening still under way no longer stands: the menu was closed, the row
  // widened, or the pane went inactive. Its capture then lands on nothing.
  const generation = useRef(0);
  const linger = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  // The page's still first (desktop), then the menu, which hides the page view under it.
  const openMenu = async () => {
    const row = own.current?.parentElement;
    if (!row || opening.current) return;
    opening.current = true;
    clearTimeout(linger.current);
    const mine = ++generation.current;
    const shown = entriesOf(moved);
    // A press elsewhere, Escape, or focus going to the native page while it is captured: the
    // menu isn't wanted any more.
    const cancel = () => {
      generation.current += 1;
    };
    const giveUp = (event: Event) => {
      if (event.type === "keydown" && (event as KeyboardEvent).key !== "Escape") return;
      if (event.type !== "pointerdown" || !own.current?.contains(event.target as Node)) cancel();
    };
    document.addEventListener("pointerdown", giveUp, true);
    document.addEventListener("keydown", giveUp, true);
    window.addEventListener("blur", cancel);
    let timer: ReturnType<typeof setTimeout> | undefined;
    const frame = await Promise.race([
      stillOf(row),
      new Promise<null>((resolve) => {
        timer = setTimeout(resolve, STILL_WAIT_MS, null);
      }),
    ]).finally(() => {
      clearTimeout(timer);
      document.removeEventListener("pointerdown", giveUp, true);
      document.removeEventListener("keydown", giveUp, true);
      window.removeEventListener("blur", cancel);
    });
    opening.current = false;
    if (generation.current !== mine) return;
    setStill(frame);
    setEntries(shown);
    setOpen(true);
  };
  const closeMenu = () => {
    generation.current += 1;
    setOpen(false);
    // The page view comes back as the menu goes; the still stays until it has.
    clearTimeout(linger.current);
    linger.current = setTimeout(() => setStill(null), STILL_LINGER_MS);
  };
  useEffect(() => () => clearTimeout(linger.current), []);
  // A pane that goes inactive keeps this mounted: its menu and still go with it.
  useEffect(() => {
    if (active) return;
    generation.current += 1;
    clearTimeout(linger.current);
    setOpen(false);
    setStill(null);
  }, [active]);

  useEffect(() => {
    const row = own.current?.parentElement;
    if (!row || pageCoversMenu()) return;
    let collapsed: HTMLElement[] = [];
    // What each moved item took in the row (its gap too), for when they'd come back.
    const took = new Map<HTMLElement, number>();
    const room = () => collapsed.reduce((total, el) => total + (took.get(el) ?? 0), 0);
    const take = (items: HTMLElement[], gap: number) => {
      for (const el of items) {
        took.set(el, widthOf(el) + gap);
        collapse(el);
      }
    };
    const update = () => {
      const address = row.querySelector(":scope > input");
      // A row not laid out (its pane hidden) has nothing to measure yet.
      if (!address || widthOf(row) === 0) return;
      const gap = gapOf(row);
      if (collapsed.length === 0) {
        const items = movable(row);
        if (items.length === 0 || widthOf(address) >= MIN_ADDRESS_WIDTH) return;
        take(items, gap);
        collapsed = items;
        setMoved(items);
        return;
      }
      // Items that showed up since (an older shell's button resolving late) move too, and
      // ones that went away (an error boundary's fallback) are forgotten.
      const added = movable(row).filter((el) => !collapsed.includes(el));
      take(added, gap);
      const kept = [...collapsed, ...added].filter((el) => el.isConnected);
      if (kept.length !== collapsed.length || added.length > 0) {
        for (const el of collapsed) if (!el.isConnected) took.delete(el);
        collapsed = kept;
        setMoved(kept);
      }
      const menuRoom = own.current ? widthOf(own.current) + gap : 0;
      if (widthOf(address) + menuRoom - room() >= MIN_ADDRESS_WIDTH + ROOM_TO_SPARE) {
        for (const el of collapsed) restore(el);
        collapsed = [];
        took.clear();
        setMoved([]);
        // Its menu goes with it, so it doesn't open again by itself when it comes back.
        generation.current += 1;
        setOpen(false);
        setStill(null);
      }
    };
    update();
    const sizes = new ResizeObserver(update);
    sizes.observe(row);
    // Children coming and going, in a group too, or showing (an old shell's design mode
    // button, unhidden when the tools' chunk fails).
    const children = new MutationObserver(update);
    children.observe(row, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["hidden"],
    });
    return () => {
      sizes.disconnect();
      children.disconnect();
      for (const el of collapsed) restore(el);
    };
  }, []);

  return (
    <div ref={own} {...{ [OWN]: "" }} className={moved.length > 0 ? "flex shrink-0" : "hidden"}>
      {/* On the viewport's own layer: `fixed` inside the panel (transformed) would be the panel's. */}
      {still &&
        createPortal(
          <img
            alt=""
            aria-hidden
            data-testid="browser-page-still"
            src={still.png}
            className="pointer-events-none fixed z-40 select-none"
            style={{
              left: still.rect.x,
              top: still.rect.y,
              width: still.rect.width,
              height: Math.min(still.rect.height, still.rect.width * still.aspect),
            }}
          />,
          getEmbedRoot() ?? document.body,
        )}
      {moved.length > 0 && (
        <DropdownMenu
          open={open}
          onOpenChange={(next) => {
            if (next) void openMenu();
            else closeMenu();
          }}
        >
          <DropdownMenuTrigger asChild>
            <Button
              componentId="browserToolbar.moreTools"
              type="button"
              variant="ghost"
              size="icon-xs"
              aria-label="More tools"
            >
              <ChevronDownIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-56">
            {/* The desktop's page view paints over this menu: hidden meanwhile, its still in its place. */}
            <SuppressBrowserView />
            {entries.map((entry, index) => (
              <Fragment
                key={`${entry.label}:${entries.slice(0, index).filter((e) => e.label === entry.label).length}`}
              >
                {entry.newGroup && <DropdownMenuSeparator />}
                <DropdownMenuItem
                  role={entry.pressed === undefined ? "menuitem" : "menuitemcheckbox"}
                  aria-checked={entry.pressed}
                  disabled={entry.disabled}
                  onSelect={() => run(entry.el)}
                >
                  <ItemIcon source={entry.el} />
                  <span className="flex-1">{entry.label}</span>
                  {entry.pressed && <CheckIcon aria-hidden className="size-4" />}
                </DropdownMenuItem>
              </Fragment>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}
