import { useEffect, useLayoutEffect, useRef } from "react";

const FIRST_BLOCK_MS = 120;
const BLOCK_STEP_MS = 80;
const FADE_MS = 140;
// Longer replies finish their entrance on the same beat as a four-block reply.
const LAST_BLOCK_MS = FIRST_BLOCK_MS + 3 * BLOCK_STEP_MS;
const SETTLE_MS = LAST_BLOCK_MS + FADE_MS;
const BLOCKS = ".chat-markdown > :not(ul, ol), .chat-markdown > :is(ul, ol) > li";

/** Fade the rendered Markdown in place so lists, links and code keep their native DOM. */
export function useFinalAnswerReveal(key: string | null, watchKey: string | null, live: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  const observerRef = useRef<MutationObserver | null>(null);

  const visible = useRef<{ key: string; count: number } | null>(null);
  // A native stream can identify its final message after some paragraphs are on screen.
  useLayoutEffect(() => {
    if (!key && watchKey && ref.current) {
      visible.current = { key: watchKey, count: ref.current.querySelectorAll(BLOCKS).length };
    }
  });

  useLayoutEffect(() => {
    const section = ref.current;
    if (!key || !section || typeof section.animate !== "function") return;
    const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
    if (motion.matches) return;
    const animations = new Set<Animation>();
    const fade = (node: Element, delay: number, duration = FADE_MS) => {
      const animation = node.animate([{ opacity: 0 }, { opacity: 1 }], {
        delay,
        duration,
        easing: "ease-out",
        fill: "backwards",
      });
      animations.add(animation);
      animation.onfinish = () => animations.delete(animation);
    };

    const folds = section.parentElement?.querySelectorAll(".turn-fold-row");
    const heading = folds?.[folds.length - 1]?.querySelector("button");
    if (heading) fade(heading, 0, FIRST_BLOCK_MS);

    const started = performance.now();
    let shown = visible.current?.key === key ? visible.current.count : 0;
    let firstBatch = true;
    let actionsShown = false;
    let fadeEndsAt = started;
    const reveal = () => {
      const blocks = section.querySelectorAll(BLOCKS);
      if (!blocks.length) return;
      const now = performance.now();
      for (let i = shown; i < blocks.length; i++) {
        const offset = Math.min(FIRST_BLOCK_MS + (i - shown) * BLOCK_STEP_MS, LAST_BLOCK_MS);
        const delay = firstBatch ? Math.max(0, started + offset - now) : 0;
        fade(blocks[i]!, delay);
        fadeEndsAt = Math.max(fadeEndsAt, now + delay + FADE_MS);
      }
      shown = Math.max(shown, blocks.length);
      firstBatch = false;
      if (actionsShown || section.hasAttribute("data-answer-streaming")) return;
      // The parent retains its hover, focus and mobile visibility rules.
      const actions = section
        .closest('[data-role="assistant"]')
        ?.querySelector("[data-assistant-actions]");
      for (const child of Array.from(actions?.children ?? []))
        fade(child, Math.max(0, fadeEndsAt - now));
      actionsShown = true;
    };
    reveal();
    const observer = new MutationObserver(reveal);
    observer.observe(section, {
      childList: true,
      subtree: true,
      attributeFilter: ["data-answer-streaming"],
    });
    observerRef.current = observer;
    const stop = () => {
      observer.disconnect();
      observerRef.current = null;
      for (const animation of animations) animation.cancel();
    };
    motion.addEventListener("change", stop, { once: true });
    return () => {
      motion.removeEventListener("change", stop);
      stop();
    };
  }, [key]);

  // Allow the Markdown renderer's final throttled update to land, then release the observer.
  useEffect(() => {
    const observer = observerRef.current;
    if (!observer || live) return;
    const timeout = window.setTimeout(() => observer.disconnect(), SETTLE_MS);
    return () => window.clearTimeout(timeout);
  }, [key, live]);
  return ref;
}
