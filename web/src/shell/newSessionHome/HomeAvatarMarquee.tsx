import { Component, createRef, useEffect, useRef, useState } from "react";
import { PixelOmni, type PixelOmniProps, type PixelScene } from "@/components/pixelAvatars";
import { otto } from "@/components/pixelAvatars/avatars/otto";
import { pip } from "@/components/pixelAvatars/avatars/pip";
import { rivet } from "@/components/pixelAvatars/avatars/rivet";
import { vixie } from "@/components/pixelAvatars/avatars/vixie";
import { clover } from "@/components/pixelAvatars/avatars/clover";
import { bibi } from "@/components/pixelAvatars/avatars/bibi";
import { sol } from "@/components/pixelAvatars/avatars/sol";
import { quill } from "@/components/pixelAvatars/avatars/quill";
import { axel } from "@/components/pixelAvatars/avatars/axel";
import { boo } from "@/components/pixelAvatars/avatars/boo";
import { blob } from "@/components/pixelAvatars/avatars/blob";
import { gemma } from "@/components/pixelAvatars/avatars/gemma";
import { nimbus } from "@/components/pixelAvatars/avatars/nimbus";
import { hugo } from "@/components/pixelAvatars/avatars/hugo";
import { orbit } from "@/components/pixelAvatars/avatars/orbit";
import { tilda } from "@/components/pixelAvatars/avatars/tilda";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { BRAND_HARNESSES, HarnessBrandIcon } from "@/components/onboarding/harnessBrand";
import { usePrefersReducedMotion } from "@/hooks/usePrefersReducedMotion";
import { AVATAR_DISSOLVE_MS } from "./pixelAvatarDissolve";
import { createMarqueeSceneQueue } from "./marqueeSceneQueue";
import { useHomeAvatarSwaps } from "./useHomeAvatarSwaps";

const INITIAL_AVATARS = [
  otto,
  pip,
  rivet,
  vixie,
  clover,
  bibi,
  sol,
  quill,
  axel,
  boo,
  blob,
  gemma,
  nimbus,
  hugo,
  orbit,
  tilda,
];
const AVATAR_SLOTS = INITIAL_AVATARS.map((avatar, index) => ({
  id: `${avatar.seed}:first`,
  index,
}));
const AVATAR_STEP = 68;
const MARQUEE_SPEED = 13.823;
const CYCLE_WIDTH = INITIAL_AVATARS.length * AVATAR_STEP;

function wrappedPosition(index: number, offset: number): number {
  return (
    ((((index * AVATAR_STEP + offset + AVATAR_STEP) % CYCLE_WIDTH) + CYCLE_WIDTH) % CYCLE_WIDTH) -
    AVATAR_STEP
  );
}
interface ActionSnapshot {
  display: string;
  paths: Map<string, string>;
}

// Preserve the outgoing scene until the renderer's animation effect takes over.
class MarqueePixelAvatar extends Component<PixelOmniProps, unknown, ActionSnapshot | null> {
  private svg = createRef<SVGSVGElement>();

  override getSnapshotBeforeUpdate(previous: PixelOmniProps): ActionSnapshot | null {
    if (
      previous.scene === this.props.scene ||
      previous.avatar.seed !== this.props.avatar.seed ||
      previous.animated === false ||
      this.props.animated === false
    )
      return null;
    const action = this.svg.current?.querySelector<SVGGElement>("[data-pixel-action]");
    return action
      ? {
          display: action.style.display,
          paths: new Map(
            [...action.querySelectorAll<SVGPathElement>("[data-action-role]")].map((path) => [
              path.dataset.actionRole!,
              path.getAttribute("d") ?? "",
            ]),
          ),
        }
      : null;
  }

  override componentDidUpdate(
    _previous: PixelOmniProps,
    _state: unknown,
    snapshot: ActionSnapshot | null,
  ) {
    if (!snapshot) return;
    const action = this.svg.current?.querySelector<SVGGElement>("[data-pixel-action]");
    if (!action) return;
    action.style.display = snapshot.display;
    for (const path of action.querySelectorAll<SVGPathElement>("[data-action-role]")) {
      path.setAttribute("d", snapshot.paths.get(path.dataset.actionRole!) ?? "");
    }
  }

  override render() {
    return <PixelOmni {...this.props} ref={this.svg} />;
  }
}

export function HomeAvatarMarquee() {
  const viewport = useRef<HTMLDivElement>(null);
  const slots = useRef<(HTMLDivElement | null)[]>([]);
  const offset = useRef(-12);
  const viewportWidth = useRef(0);
  const protectedSlots = useRef<ReadonlySet<number>>(new Set());
  const reduced = usePrefersReducedMotion();
  const [visible, setVisible] = useState(false);
  const [pageVisible, setPageVisible] = useState(
    () => typeof document === "undefined" || !document.hidden,
  );
  const playing = visible && pageVisible && !reduced;
  const { avatars, swaps, swappingIndicesRef } = useHomeAvatarSwaps(
    INITIAL_AVATARS,
    playing,
    2,
    protectedSlots,
  );
  const [activity, setActivity] = useState<{ index: number; scene: PixelScene } | null>(null);
  const [nextScene] = useState(createMarqueeSceneQueue);

  useEffect(() => {
    const update = () => setPageVisible(!document.hidden);
    document.addEventListener("visibilitychange", update);
    if (!viewport.current || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return () => document.removeEventListener("visibilitychange", update);
    }
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting));
    observer.observe(viewport.current);
    return () => {
      document.removeEventListener("visibilitychange", update);
      observer.disconnect();
    };
  }, []);

  useEffect(() => {
    const element = viewport.current;
    if (!element) return;
    let target = -1;
    let active: number | null = null;
    let leaving: number | null = null;
    let enterAfter = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    let animationFrame = 0;
    let previousTime: number | null = null;
    const normalize = (index: number) =>
      ((index % INITIAL_AVATARS.length) + INITIAL_AVATARS.length) % INITIAL_AVATARS.length;
    const protect = () => {
      protectedSlots.current = new Set([
        normalize(target - 1),
        target,
        normalize(target + 1),
        ...(leaving === null ? [] : [leaving]),
      ]);
    };
    const enter = () => {
      if (disposed) return;
      if (performance.now() < enterAfter || swappingIndicesRef.current.has(target)) {
        timer = setTimeout(enter, Math.max(50, enterAfter - performance.now()));
        return;
      }
      active = target;
      leaving = null;
      protect();
      setActivity({ index: active, scene: nextScene() });
    };
    const updateCenter = () => {
      if (!playing || !viewportWidth.current) return;
      const next = normalize(
        Math.round((viewportWidth.current / 2 - offset.current - AVATAR_STEP / 2) / AVATAR_STEP),
      );
      if (next === target) return;
      target = next;
      if (active !== null) {
        leaving = active;
        active = null;
        enterAfter = performance.now() + AVATAR_DISSOLVE_MS + 70;
        setActivity(null);
      }
      protect();
      clearTimeout(timer);
      enter();
    };
    const paint = () => {
      for (let index = 0; index < slots.current.length; index++) {
        const slot = slots.current[index];
        if (slot) slot.style.transform = `translateX(${wrappedPosition(index, offset.current)}px)`;
      }
      updateCenter();
    };
    const resize = () => {
      if (disposed) return;
      viewportWidth.current = element.clientWidth;
      paint();
    };
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(resize);
    observer?.observe(element);
    resize();
    if (playing) {
      const advance = (time: number) => {
        if (disposed) return;
        const delta = previousTime === null ? 0 : Math.max(0, time - previousTime);
        previousTime = time;
        offset.current = (offset.current - (delta / 1000) * MARQUEE_SPEED) % CYCLE_WIDTH;
        paint();
        animationFrame = requestAnimationFrame(advance);
      };
      animationFrame = requestAnimationFrame(advance);
    } else {
      setActivity(null);
      protectedSlots.current = new Set();
    }
    return () => {
      disposed = true;
      clearTimeout(timer);
      cancelAnimationFrame(animationFrame);
      observer?.disconnect();
      protectedSlots.current = new Set();
    };
  }, [playing, nextScene, swappingIndicesRef]);

  return (
    <div ref={viewport} className="home-avatar-marquee" data-playing={playing} aria-hidden="true">
      <div className="home-avatar-track">
        {AVATAR_SLOTS.map(({ id, index }) => {
          const avatar = avatars[index];
          const swap = swaps.find((item) => item.index === index);
          const harness = BRAND_HARNESSES[index % BRAND_HARNESSES.length];
          return (
            <div
              key={id}
              ref={(node) => {
                slots.current[index] = node;
              }}
              className="home-avatar-slot"
              data-avatar-slot={index}
              style={{ transform: `translateX(${wrappedPosition(index, offset.current)}px)` }}
            >
              <MarqueePixelAvatar
                avatar={swap?.frame ?? avatar}
                size={56}
                background={false}
                decorative
                scene={playing && activity?.index === index ? activity.scene : "default"}
                animated={playing && !swap}
                transition="dissolve"
                data-marquee-scene={
                  playing && activity?.index === index ? activity.scene : "default"
                }
              />
              <span className="home-avatar-harness">
                {harness === "codex" ? (
                  <ComposerAgentIcon
                    agent={{ name: "codex-native-ui", harness: "codex-native" }}
                    className="size-[14px]"
                  />
                ) : (
                  <HarnessBrandIcon harness={harness} size={14} />
                )}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}
