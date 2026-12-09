/** Run an interval only while visible, with one immediate catch-up when shown. */
export function startVisibleInterval(callback: () => void, intervalMs: number): () => void {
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
    callback();
    start();
  };
  if (document.visibilityState !== "hidden") start();
  document.addEventListener("visibilitychange", onVisibilityChange);
  return () => {
    clear();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
