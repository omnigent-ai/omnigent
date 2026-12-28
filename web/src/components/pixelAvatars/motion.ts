import type {
  PixelArtwork,
  PixelAvatarDefinition,
  PixelEmotion,
  PixelScene,
  PixelTransition,
  PixelFrame,
} from "./types";
import { transitionPixelFrame, pixelFramePaths } from "./poses";
import {
  actionPixelFrame,
  blinkOffset,
  pixelActionStepDuration,
  pixelActionInitialStep,
} from "./activities";
import { emotionPixelFrame, sleepyPixelFrame, PIXEL_EMOTION_STEP_DURATION } from "./emotions";

interface MotionEntry {
  svg: SVGSVGElement;
  visible: boolean;
  step: (delta: number) => void;
  finish: () => void;
}
interface MotionState {
  artwork: PixelArtwork;
  seed: string;
  action: PixelScene;
  frame: PixelFrame;
  transitioning: boolean;
  baseElapsed: number;
  emotion: PixelEmotion;
  emotionElapsed: number;
}
type MotionBinding = ((preserve?: boolean) => void) & {
  setEmotion: (emotion: PixelEmotion) => void;
};
const clocks = new WeakMap<Document, ReturnType<typeof createClock>>(),
  bindings = new WeakMap<SVGSVGElement, MotionBinding>(),
  states = new WeakMap<SVGSVGElement, MotionState>();
export const PIXEL_TRANSITION_DURATION = 650;

function createClock(doc: Document) {
  const win = doc.defaultView!,
    entries = new Set<MotionEntry>(),
    observed = new WeakMap<Element, MotionEntry>();
  const media = win.matchMedia?.("(prefers-reduced-motion: reduce)");
  let raf = 0,
    previousTime: number | null = null;
  const active = () =>
    !doc.hidden && !media?.matches && [...entries].some((entry) => entry.visible);
  function frame(time: number) {
    raf = 0;
    const delta = previousTime === null ? 0 : Math.max(0, time - previousTime);
    previousTime = time;
    for (const entry of entries) if (entry.visible) entry.step(delta);
    if (active()) raf = win.requestAnimationFrame(frame);
    else previousTime = null;
  }
  function sync() {
    if (media?.matches) for (const entry of entries) entry.finish();
    if (active()) {
      if (!raf) raf = win.requestAnimationFrame(frame);
    } else {
      if (raf) win.cancelAnimationFrame(raf);
      raf = 0;
      previousTime = null;
    }
  }
  const observer =
    typeof win.IntersectionObserver === "function"
      ? new win.IntersectionObserver(
          (changes) => {
            for (const change of changes) {
              const entry = observed.get(change.target);
              if (entry) entry.visible = change.isIntersecting;
            }
            sync();
          },
          { rootMargin: "32px" },
        )
      : null;
  doc.addEventListener("visibilitychange", sync);
  if (media?.addEventListener) media.addEventListener("change", sync);
  else media?.addListener?.(sync);
  return {
    add(entry: MotionEntry) {
      entries.add(entry);
      observed.set(entry.svg, entry);
      observer?.observe(entry.svg);
      sync();
    },
    remove(entry: MotionEntry) {
      if (!entries.delete(entry)) return;
      observed.delete(entry.svg);
      observer?.unobserve(entry.svg);
      sync();
      if (entries.size) return;
      observer?.disconnect();
      doc.removeEventListener("visibilitychange", sync);
      if (media?.removeEventListener) media.removeEventListener("change", sync);
      else media?.removeListener?.(sync);
      clocks.delete(doc);
    },
  };
}

export function setPixelEmotion(svg: SVGSVGElement, emotion: PixelEmotion = "default") {
  bindings.get(svg)?.setEmotion(emotion);
}

export function bindPixelAction(
  svg: SVGSVGElement,
  artwork: PixelArtwork,
  identity: PixelAvatarDefinition,
  action: PixelScene = "default",
  instance = "",
  transition: PixelTransition = "dissolve",
  initialEmotion: PixelEmotion = "default",
) {
  let emotion = initialEmotion;
  bindings.get(svg)?.(true);
  const empty = { tile: artwork.tile, colors: identity.colors, pixels: [] };
  const initialStep = pixelActionInitialStep(action);
  const goal =
    action === "default" ? empty : actionPixelFrame(identity, artwork, action, initialStep);
  const retained = states.get(svg);
  const same = retained?.artwork === artwork && retained.seed === identity.seed;
  const initial = same ? retained.frame : empty;
  const changing = same
    ? retained.action !== action || retained.transitioning
    : action !== "default";
  const plan = { ...goal, initial };
  const rest = svg.querySelector<SVGGElement>("[data-pixel-rest]")!,
    blink = svg.querySelector<SVGGElement>("[data-pixel-blink]")!,
    overlay = svg.querySelector<SVGGElement>("[data-pixel-action]")!;
  const paths = new Map(
    [...overlay.querySelectorAll<SVGPathElement>("[data-action-role]")].map((path) => [
      path.dataset.actionRole!,
      path,
    ]),
  );
  const blinkPaths = new Map(
    [...blink.querySelectorAll<SVGPathElement>("[data-blink-role]")].map((path) => [
      path.dataset.blinkRole!,
      path,
    ]),
  );
  const cue = svg.querySelector<SVGGElement>("[data-pixel-emotion-prop]");
  const cuePaths = new Map(
    [...(cue?.querySelectorAll<SVGPathElement>("[data-emotion-role]") || [])].map((path) => [
      path.dataset.emotionRole!,
      path,
    ]),
  );
  const offset = blinkOffset(`${identity.seed}:${instance}`);
  let previous: string | undefined,
    previousBlink: string | undefined,
    elapsed = 0,
    baseElapsed = same ? retained.baseElapsed : 0;
  let emotionElapsed = same && retained.emotion === emotion ? retained.emotionElapsed || 0 : 0;
  function paintBackground(closed: boolean, still = false) {
    const expressing = emotion !== "default";
    const phase = expressing
      ? still
        ? 3
        : Math.floor(emotionElapsed / PIXEL_EMOTION_STEP_DURATION) % 8
      : 0;
    rest.style.display = closed || expressing ? "none" : "";
    blink.style.display = closed || expressing ? "" : "none";
    svg.dataset.pixelBlink = closed ? "closed" : "open";
    svg.dataset.pixelEmotion = emotion;
    const key = `${emotion}:${phase}:${closed}`;
    if (previousBlink === key) return;
    previousBlink = key;
    if (cue) {
      cue.style.display = emotion === "sleepy" ? "" : "none";
      const framePaths =
        emotion === "sleepy" ? pixelFramePaths(sleepyPixelFrame(identity, artwork, phase)) : {};
      for (const [role, path] of cuePaths) path.setAttribute("d", framePaths[role] || "");
    }
    if (closed || expressing) {
      const framePaths = pixelFramePaths(
        emotionPixelFrame(identity, artwork, emotion, phase, closed),
      );
      for (const [role, path] of blinkPaths) path.setAttribute("d", framePaths[role] || "");
    }
  }
  function paint(frame: PixelFrame, key: string, transitioning = false, visible = true) {
    // Retain only the foreground for interruption/rebinding. The independently
    // blinking portrait always stays in its original mounted SVG layers.
    states.set(svg, {
      artwork,
      seed: identity.seed,
      action,
      frame,
      transitioning,
      baseElapsed,
      emotion,
      emotionElapsed,
    });
    overlay.style.display = visible ? "" : "none";
    overlay.style.opacity = "1";
    svg.dataset.pixelState = transitioning ? "transition" : action;
    svg.dataset.pixelTransition = transition;
    if (previous === key) return;
    previous = key;
    const framePaths = pixelFramePaths(frame);
    for (const [role, path] of paths) path.setAttribute("d", framePaths[role] || "");
  }
  const entry = {
    svg,
    visible: true,
    step(delta: number) {
      elapsed += delta;
      baseElapsed += delta;
      emotionElapsed += delta;
      const closed = (baseElapsed + offset) % 2500 < 140;
      const transporting = changing && elapsed < PIXEL_TRANSITION_DURATION;
      paintBackground(closed);
      if (transporting) {
        const phase = Math.round((elapsed / PIXEL_TRANSITION_DURATION) * 12) / 12;
        paint(transitionPixelFrame(plan, phase, transition), `transition:${phase}`, true);
      } else if (action === "default") {
        paint(empty, "default", false, false);
      } else {
        const phase =
          initialStep +
          Math.floor(
            Math.max(0, elapsed - (changing ? PIXEL_TRANSITION_DURATION : 0)) /
              pixelActionStepDuration(action),
          );
        paint(
          actionPixelFrame(identity, artwork, action, phase),
          `action:${phase % 8}`,
          false,
          true,
        );
      }
    },
    finish() {
      elapsed = PIXEL_TRANSITION_DURATION;
      paintBackground(false, true);
      paint(
        action === "default" ? empty : actionPixelFrame(identity, artwork, action, 3),
        "reduced",
        false,
        action !== "default",
      );
    },
  };
  paintBackground((baseElapsed + offset) % 2500 < 140);
  paint(initial, "initial", changing, changing || action !== "default");
  const doc = svg.ownerDocument;
  let clock: ReturnType<typeof createClock> | undefined;
  if (typeof doc.defaultView?.requestAnimationFrame !== "function") entry.finish();
  else {
    clock = clocks.get(doc);
    if (!clock) clocks.set(doc, (clock = createClock(doc)));
    clock.add(entry);
  }
  let disposed = false;
  const cleanup = (preserve = false) => {
    if (disposed) return;
    disposed = true;
    clock?.remove(entry);
    if (!preserve) {
      rest.style.display = "";
      blink.style.display = "none";
      overlay.style.display = "none";
      states.delete(svg);
      if (cue) cue.style.display = "none";
      delete svg.dataset.pixelState;
      delete svg.dataset.pixelBlink;
      delete svg.dataset.pixelTransition;
      delete svg.dataset.pixelEmotion;
    }
    bindings.delete(svg);
  };
  cleanup.setEmotion = (next: PixelEmotion) => {
    if (emotion === next) return;
    emotion = next;
    emotionElapsed = 0;
    const win = svg.ownerDocument.defaultView;
    const still =
      typeof win?.requestAnimationFrame !== "function" ||
      win.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    paintBackground(!still && (baseElapsed + offset) % 2500 < 140, still);
  };
  bindings.set(svg, cleanup);
  return cleanup;
}
