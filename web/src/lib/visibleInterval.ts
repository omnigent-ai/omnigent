import { reducedUiPollingEnabled, subscribeServerInfo } from "./capabilities";

/** Apply the server's visibility policy, catching up once when a paused tab is shown. */
export function startVisibleInterval(
  callback: () => void,
  intervalMs: number,
  onVisible: () => void = callback,
): () => void {
  if (typeof document === "undefined" || typeof window === "undefined") return () => {};
  let pauseWhileHidden = reducedUiPollingEnabled();
  let timer: number | undefined;
  const clear = () => {
    window.clearInterval(timer);
    timer = undefined;
  };
  const start = () => {
    timer = window.setInterval(callback, intervalMs);
  };
  const onVisibilityChange = () => {
    if (!pauseWhileHidden) return;
    clear();
    if (document.visibilityState === "hidden") return;
    onVisible();
    start();
  };
  if (!pauseWhileHidden || document.visibilityState !== "hidden") start();
  document.addEventListener("visibilitychange", onVisibilityChange);
  const unsubscribe = subscribeServerInfo(() => {
    const next = reducedUiPollingEnabled();
    if (pauseWhileHidden === next) return;
    pauseWhileHidden = next;
    clear();
    if (!pauseWhileHidden || document.visibilityState !== "hidden") start();
  });
  return () => {
    unsubscribe();
    clear();
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };
}
