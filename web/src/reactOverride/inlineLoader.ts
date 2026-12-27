/// <reference lib="dom" />
// Serialized with toString() into the built loader file (inline in dev), so it can't import
// anything: its list of override globals copies setup's overrideNames (a test keeps them equal).
export async function runInlineLoader(
  importModule: (url: string) => Promise<{ default?: unknown }>,
  reloadOnReact18: () => void,
  dev: boolean,
) {
  const reactWindow = window as Window & {
    __OMNIGENT_REACT_VERSION?: number;
    __OMNIGENT_REACT_OVERRIDE?: { version: string };
  };
  const committed = () => reactWindow.__OMNIGENT_REACT_OVERRIDE?.version?.startsWith("19.");
  let rethrowEarlyError: (() => never) | undefined;
  if (reactWindow.__OMNIGENT_REACT_VERSION === 19) {
    const globals = globalThis as unknown as Record<string, unknown>;
    const reactAlreadyLoaded = () =>
      [
        "__OMNIGENT_REACT_OVERRIDE",
        "__OMNIGENT_JSX_RUNTIME_OVERRIDE",
        "__OMNIGENT_JSX_DEV_RUNTIME_OVERRIDE",
        "__OMNIGENT_REACT_DOM_OVERRIDE",
        "__OMNIGENT_REACT_DOM_CLIENT_OVERRIDE",
      ].some((name) => globals[name] != null);
    try {
      if (reactAlreadyLoaded()) throw new Error("React loaded before the override");
      const react19 = document.querySelector<HTMLMetaElement>(
        'meta[name="omnigent-react19-entry"]',
      );
      if (!react19?.content) throw new Error("Missing React 19 entry");
      // An external module resolves relative URLs against itself, so use the document's base.
      const loader = await importModule(new URL(react19.content, document.baseURI).href);
      if (!loader.default || typeof (loader.default as PromiseLike<unknown>).then !== "function")
        throw new Error("Invalid React 19 entry");
      await loader.default;
    } catch (error) {
      if (committed()) {
        reloadOnReact18();
        return;
      }
      if (reactAlreadyLoaded()) {
        console.warn("React loaded before the override; staying on React 18", error);
        if (dev) {
          const earlyError = new Error("React loaded before the override");
          rethrowEarlyError = () => {
            throw earlyError;
          };
        }
      } else {
        console.warn("React 19 entry failed; falling back to React 18", error);
      }
    }
  }
  try {
    const app = document.getElementById("omnigent-app-entry") as HTMLLinkElement | null;
    if (!app) throw new Error("Missing app entry");
    // The module script keeps the document load event pending for the app graph.
    const appScript = document.createElement("script");
    appScript.type = "module";
    appScript.crossOrigin = "anonymous";
    appScript.src = app.href;
    const scriptReady = new Promise<void>((resolve, reject) => {
      appScript.onload = () => resolve();
      appScript.onerror = () => reject(new Error("App entry script failed to load"));
    });
    document.head.append(appScript);
    await Promise.all([importModule(appScript.src), scriptReady]);
  } catch (error) {
    if (!committed()) throw error;
    reloadOnReact18();
    return;
  }
  rethrowEarlyError?.();
}
