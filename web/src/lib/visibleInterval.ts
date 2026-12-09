/** Run only while visible, using onVisible for catch-up (the interval callback by default). */
export function startVisibleInterval(
  callback: () => void,
  intervalMs: number,
  onVisible: () => void = callback,
): () => void {
  if (typeof document === "undefined" || typeof window === "undefined") return () => {};
  let timer: number | undefined;
  const clear = () => {
    window.clearInterval(timer);
    timer = undefined;
  };
  const start = () => {
    timer = window.setInterval(callback, intervalMs);
  };
  const onVisibilityChange = () => {
    clear();
    if (document.visibilityState === "hidden") return;
    onVisible();
    start();
  };
  if (document.visibilityState !== "hidden") start();
  document.addEventListener("visibilitychange", onVisibilityChange);
  return () => {
    clear();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
