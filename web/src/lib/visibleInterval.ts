import { reducedUiPollingEnabled } from "./capabilities";

/** Apply the server's visibility policy, catching up once when a paused tab is shown. */
export function startVisibleInterval(
  callback: () => void,
  intervalMs: number,
  onVisible: () => void = callback,
): () => void {
  if (typeof document === "undefined" || typeof window === "undefined") return () => {};
  if (!reducedUiPollingEnabled()) {
    const timer = window.setInterval(callback, intervalMs);
    return () => window.clearInterval(timer);
  }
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
