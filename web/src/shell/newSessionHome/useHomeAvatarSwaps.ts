import { useEffect, useRef, useState } from "react";
import type { PixelAvatarDefinition } from "@/components/pixelAvatars";
import { chooseRandomHomeAvatar } from "./pixelAvatarPool";
import {
  AVATAR_DISSOLVE_MS,
  AVATAR_DISSOLVE_STEPS,
  createAvatarDissolveFrames,
} from "./pixelAvatarDissolve";

export function useHomeAvatarSwaps(
  initialAvatars: PixelAvatarDefinition[],
  enabled: boolean,
  swapCount?: number,
  protectedIndicesRef?: { current: ReadonlySet<number> },
) {
  const [avatars, setAvatars] = useState(initialAvatars);
  const avatarsRef = useRef(avatars);
  const [swaps, setSwaps] = useState<{ index: number; frame: PixelAvatarDefinition }[]>([]);
  const swappingIndicesRef = useRef<ReadonlySet<number>>(new Set());

  useEffect(() => {
    setSwaps([]);
    swappingIndicesRef.current = new Set();
    if (!enabled) return;
    let disposed = false;
    let busy = false;
    let animationFrame = 0;
    const swapAvatar = () => {
      if (disposed || busy || document.hidden) return;
      busy = true;
      const excluded = new Set(avatarsRef.current.map((avatar) => avatar.seed));
      const nextAvatars: PixelAvatarDefinition[] = [];
      const count = swapCount ?? 4 + Math.floor(Math.random() * 3);
      for (let index = 0; index < count; index++) {
        const avatar = chooseRandomHomeAvatar(excluded);
        if (!avatar) break;
        excluded.add(avatar.seed);
        nextAvatars.push(avatar);
      }
      const slots = avatarsRef.current
        .map((_, index) => index)
        .filter((index) => !protectedIndicesRef?.current.has(index));
      const changes = nextAvatars.slice(0, slots.length).map((avatar) => ({
        index: slots.splice(Math.floor(Math.random() * slots.length), 1)[0],
        avatar,
      }));
      swappingIndicesRef.current = new Set(changes.map((change) => change.index));
      const finish = () => {
        avatarsRef.current = avatarsRef.current.map(
          (avatar, slot) => changes.find((change) => change.index === slot)?.avatar ?? avatar,
        );
        setAvatars(avatarsRef.current);
        setSwaps([]);
        swappingIndicesRef.current = new Set();
        busy = false;
      };
      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        finish();
        return;
      }
      const frameSets = changes.map((change) => ({
        index: change.index,
        frames: createAvatarDissolveFrames(avatarsRef.current[change.index], change.avatar),
      }));
      const started = performance.now();
      let previousStep = -1;
      const animateSwap = (now: number) => {
        if (disposed) return;
        const step = Math.min(
          AVATAR_DISSOLVE_STEPS,
          Math.round(((now - started) / AVATAR_DISSOLVE_MS) * AVATAR_DISSOLVE_STEPS),
        );
        if (step === AVATAR_DISSOLVE_STEPS) {
          finish();
          return;
        }
        if (step !== previousStep) {
          previousStep = step;
          setSwaps(frameSets.map((item) => ({ index: item.index, frame: item.frames[step] })));
        }
        animationFrame = requestAnimationFrame(animateSwap);
      };
      animationFrame = requestAnimationFrame(animateSwap);
    };

    const timer = setInterval(swapAvatar, 3000);
    return () => {
      disposed = true;
      clearInterval(timer);
      cancelAnimationFrame(animationFrame);
      swappingIndicesRef.current = new Set();
    };
  }, [enabled, swapCount, protectedIndicesRef]);

  return { avatars, swaps, swappingIndicesRef };
}
