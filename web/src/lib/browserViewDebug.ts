function enabled(): boolean {
  try {
    return localStorage.getItem("omnigent:debug-browser-view") === "1";
  } catch {
    return false;
  }
}

export function logBrowserView(site: string, phase: string, details: unknown): void {
  if (!enabled()) return;
  console.debug(
    "[browser-view]",
    JSON.stringify({
      time: performance.timeOrigin + performance.now(),
      site,
      phase,
      details,
    }),
  );
}

export function traceBrowserView<T>(
  site: string,
  method: string,
  args: unknown[],
  invoke: () => Promise<T> | undefined,
): Promise<T> | undefined {
  if (!enabled()) return invoke();
  logBrowserView(site, "call", { method, args });
  try {
    return invoke()?.then(
      (result) => {
        logBrowserView(site, "ack", { method, result });
        return result;
      },
      (error: unknown) => {
        logBrowserView(site, "ack-error", { method, error: String(error) });
        throw error;
      },
    );
  } catch (error) {
    logBrowserView(site, "call-error", { method, error: String(error) });
    throw error;
  }
}
