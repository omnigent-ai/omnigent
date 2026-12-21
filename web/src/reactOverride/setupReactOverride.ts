import { reloadOnReact18 } from "./reloadOnReact18";

export interface ReactLoaders {
  react: () => { version: string; Fragment: symbol; createElement: (type: symbol) => unknown };
  jsx: () => { jsx: unknown; Fragment: symbol };
  jsxDev: () => { jsxDEV?: unknown; Fragment: symbol };
  dom: () => { version: string };
  client: () => { version: string };
  reactIs: () => { isFragment: (element: unknown) => boolean };
}

declare global {
  interface Window {
    __OMNIGENT_REACT_VERSION?: number;
    __OMNIGENT_REACT_OVERRIDE?: { version: string };
  }
}

const overrideNames = [
  "__OMNIGENT_REACT_OVERRIDE",
  "__OMNIGENT_JSX_RUNTIME_OVERRIDE",
  "__OMNIGENT_JSX_DEV_RUNTIME_OVERRIDE",
  "__OMNIGENT_REACT_DOM_OVERRIDE",
  "__OMNIGENT_REACT_DOM_CLIENT_OVERRIDE",
  "__OMNIGENT_REACT_IS_OVERRIDE",
] as const;

export async function setupReactOverride(
  loaders: ReactLoaders | Promise<ReactLoaders>,
  reload = reloadOnReact18,
): Promise<void> {
  if (window.__OMNIGENT_REACT_VERSION !== 19) return;
  const globals = globalThis as unknown as Record<string, unknown>;
  const reactAlreadyLoaded = () => {
    if (!overrideNames.some((name) => globals[name] != null)) return false;
    console.warn("React loaded before the override; staying on React 18");
    if (import.meta.env.DEV) throw new Error("React loaded before the override");
    return true;
  };
  if (reactAlreadyLoaded()) return;
  let loaded: ReactLoaders;
  try {
    loaded = await loaders;
  } catch (error) {
    if (reactAlreadyLoaded()) return;
    console.warn("React 19 entry failed; falling back to React 18", error);
    return;
  }
  if (reactAlreadyLoaded()) return;
  let committed = false;
  try {
    const react = loaded.react();
    if (!react.version.startsWith("19.")) throw new Error("Wrong React version");
    globals.__OMNIGENT_REACT_OVERRIDE = react;
    committed = true;
    const jsx = loaded.jsx();
    if (typeof jsx.jsx !== "function" || jsx.Fragment !== react.Fragment)
      throw new Error("Invalid JSX runtime");
    globals.__OMNIGENT_JSX_RUNTIME_OVERRIDE = jsx;
    const jsxDev = loaded.jsxDev();
    if (
      jsxDev.Fragment !== react.Fragment ||
      (import.meta.env.DEV && typeof jsxDev.jsxDEV !== "function")
    )
      throw new Error("Invalid development JSX runtime");
    globals.__OMNIGENT_JSX_DEV_RUNTIME_OVERRIDE = jsxDev;
    const dom = loaded.dom();
    if (!dom.version.startsWith(react.version)) throw new Error("Wrong React DOM version");
    globals.__OMNIGENT_REACT_DOM_OVERRIDE = dom;
    const client = loaded.client();
    if (!client.version.startsWith(react.version))
      throw new Error("Wrong React DOM client version");
    globals.__OMNIGENT_REACT_DOM_CLIENT_OVERRIDE = client;
    const reactIs = loaded.reactIs();
    if (!reactIs.isFragment(react.createElement(react.Fragment)))
      throw new Error("Wrong React type-inspection version");
    globals.__OMNIGENT_REACT_IS_OVERRIDE = reactIs;
  } catch (error) {
    console.warn("React 19 setup failed; falling back to React 18", error);
    if (!committed) return;
    reload();
    return new Promise<void>(() => {});
  }
}
