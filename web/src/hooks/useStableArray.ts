import { useRef } from "react";

// Keep the previous array while a recompute holds the same elements, so a
// value derived from it doesn't change on unrelated parent renders.
export function useStableArray<T>(next: T[]): T[] {
  const ref = useRef(next);
  const previous = ref.current;
  if (
    previous !== next &&
    (previous.length !== next.length || next.some((item, index) => item !== previous[index]))
  ) {
    ref.current = next;
  }
  return ref.current;
}
