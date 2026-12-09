import { getCachedServerInfo, initialServerInfo, reducedUiPollingEnabled } from "./capabilities";

/** Apply the server's visibility policy, catching up once when a paused tab is shown. */
export function startVisibleInterval(
  callback: () => void,
  intervalMs: number,
  onVisible: () => void = callback,
): () => void {
  if (typeof document === "undefined" || typeof window === "undefined") return () => {};
  const pauseWhileHidden = reducedUiPollingEnabled();
  let cancelled = false;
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
  if (!pauseWhileHidden || document.visibilityState !== "hidden") start();
  if (pauseWhileHidden) document.addEventListener("visibilitychange", onVisibilityChange);
  if (getCachedServerInfo() === null) {
    void initialServerInfo.then(() => {
      if (cancelled || !reducedUiPollingEnabled()) return;
      clear();
      if (document.visibilityState !== "hidden") start();
      document.addEventListener("visibilitychange", onVisibilityChange);
    });
  }
  return () => {
    cancelled = true;
    clear();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
