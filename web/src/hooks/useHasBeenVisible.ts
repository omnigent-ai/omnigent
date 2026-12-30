import { useEffect, useRef, useState } from "react";

/**
 * A ref for an element, and whether that element has been on screen yet, for work
 * worth doing only once someone can see it. Without `enabled` it counts as seen.
 */
export function useHasBeenVisible<T extends Element>(enabled: boolean) {
  const ref = useRef<T>(null);
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    const element = ref.current;
    if (!enabled || seen || !element) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setSeen(true);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [enabled, seen]);
  return [ref, seen || !enabled] as const;
}
