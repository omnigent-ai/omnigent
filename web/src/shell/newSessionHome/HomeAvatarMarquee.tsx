import { Component, createRef, useEffect, useRef, useState } from "react";
import {
  PixelOmni,
  PIXEL_SCENES,
  type PixelOmniProps,
  type PixelScene,
} from "@/components/pixelAvatars";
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
const AVATAR_SLOTS = [...INITIAL_AVATARS, ...INITIAL_AVATARS].map((avatar, index) => ({
  id: `${avatar.seed}:${index < INITIAL_AVATARS.length ? "first" : "repeat"}`,
  index,
}));
const ACTIVITY_SCENES = PIXEL_SCENES.filter((scene) => scene.id !== "default").map(
  (scene) => scene.id,
);
interface ActionSnapshot {
  display: string;
  paths: Map<string, string>;
}

// Preserve the outgoing scene until the package's animation effect takes over.
class MarqueePixelAvatar extends Component<PixelOmniProps, unknown, ActionSnapshot | null> {
  private svg = createRef<SVGSVGElement>();

  override getSnapshotBeforeUpdate(previous: PixelOmniProps): ActionSnapshot | null {
    if (
      previous.scene === this.props.scene ||
      previous.avatar.seed !== this.props.avatar.seed ||
      !previous.animated ||
      !this.props.animated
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
  const [leaving, setLeaving] = useState<number | null>(null);
  const sceneBag = useRef<PixelScene[]>([]);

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
    setActivity(null);
    setLeaving(null);
    protectedSlots.current = new Set();
    if (!playing || !viewport.current || typeof IntersectionObserver === "undefined") return;
    let target: number | null = null;
    let active: number | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    const drawScene = () => {
      if (!sceneBag.current.length) sceneBag.current = [...ACTIVITY_SCENES];
      return sceneBag.current.splice(Math.floor(Math.random() * sceneBag.current.length), 1)[0];
    };
    const enter = () => {
      if (disposed || target === null) return;
      if (swappingIndicesRef.current.has(target % INITIAL_AVATARS.length)) {
        timer = setTimeout(enter, 100);
        return;
      }
      active = target;
      setLeaving(null);
      setActivity({ index: target, scene: drawScene() });
    };
    const observer = new IntersectionObserver(
      (entries) => {
        const centered = entries
          .filter((entry) => entry.isIntersecting && entry.intersectionRatio > 0.5)
          .sort((left, right) => right.intersectionRatio - left.intersectionRatio)[0];
        if (!centered) return;
        const next = Number((centered.target as HTMLElement).dataset.avatarSlot);
        if (next === target) return;
        target = next;
        const count = INITIAL_AVATARS.length;
        protectedSlots.current = new Set(
          [next - 1, next, next + 1, ...(active === null ? [] : [active])].map(
            (index) => (index + count) % count,
          ),
        );
        clearTimeout(timer);
        if (active !== null) {
          setLeaving(active);
          setActivity(null);
          active = null;
          timer = setTimeout(enter, AVATAR_DISSOLVE_MS + 70);
        } else enter();
      },
      { root: viewport.current, rootMargin: "0px -40% 0px -40%", threshold: 0.5 },
    );
    viewport.current
      .querySelectorAll("[data-avatar-slot]")
      .forEach((slot) => observer.observe(slot));
    return () => {
      disposed = true;
      clearTimeout(timer);
      observer.disconnect();
      protectedSlots.current = new Set();
    };
  }, [playing, swappingIndicesRef]);

  return (
    <div ref={viewport} className="home-avatar-marquee" data-playing={playing} aria-hidden="true">
      <div className="home-avatar-track">
        {AVATAR_SLOTS.map(({ id, index }) => {
          const avatar = avatars[index % avatars.length];
          const swap = swaps.find((item) => item.index === index % avatars.length);
          const harness = BRAND_HARNESSES[index % BRAND_HARNESSES.length];
          return (
            <div key={id} className="home-avatar-slot" data-avatar-slot={index}>
              <MarqueePixelAvatar
                avatar={swap?.frame ?? avatar}
                size={56}
                background={false}
                decorative
                scene={playing && activity?.index === index ? activity.scene : "default"}
                animated={playing && (activity?.index === index || leaving === index) && !swap}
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
