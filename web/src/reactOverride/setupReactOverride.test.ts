import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { reloadOnReact18 } from "./reloadOnReact18";
import { setupReactOverride, type ReactLoaders } from "./setupReactOverride";

const names = [
  "__OMNIGENT_REACT_OVERRIDE",
  "__OMNIGENT_JSX_RUNTIME_OVERRIDE",
  "__OMNIGENT_JSX_DEV_RUNTIME_OVERRIDE",
  "__OMNIGENT_REACT_DOM_OVERRIDE",
  "__OMNIGENT_REACT_DOM_CLIENT_OVERRIDE",
  "__OMNIGENT_REACT_IS_OVERRIDE",
];
const globals = globalThis as unknown as Record<string, unknown>;
const fragment = Symbol("fragment");
function loaders(): ReactLoaders {
  return {
    react: () => ({ version: "19.3.1", Fragment: fragment, createElement: (type) => ({ type }) }),
    jsx: () => ({ jsx: () => {}, Fragment: fragment }),
    jsxDev: () => ({ jsxDEV: () => {}, Fragment: fragment }),
    dom: () => ({ version: "19.3.1" }),
    client: () => ({ version: "19.3.1" }),
    reactIs: () => ({ isFragment: () => true }),
  };
}

beforeEach(() => {
  window.__OMNIGENT_REACT_VERSION = 19;
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  for (const name of names) Reflect.deleteProperty(globals, name);
  delete window.__OMNIGENT_REACT_VERSION;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("setupReactOverride", () => {
  it("does nothing unless 19 is selected", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    const react = vi.fn();
    await setupReactOverride({ ...loaders(), react });
    expect(react).not.toHaveBeenCalled();
  });
  it("commits compatible modules in dependency order", async () => {
    await setupReactOverride(loaders());
    expect(globals.__OMNIGENT_REACT_OVERRIDE).toMatchObject({ version: "19.3.1" });
    expect(names.every((name) => globals[name])).toBe(true);
  });
  it("falls back when fetching rejects", async () => {
    await setupReactOverride(Promise.reject(new Error("network")));
    expect(globals.__OMNIGENT_REACT_OVERRIDE).toBeUndefined();
  });
  it("falls back on a React mismatch before commit", async () => {
    const bad = loaders();
    bad.react = () => ({ version: "18.3.1", Fragment: fragment, createElement: () => null });
    const reload = vi.fn();
    await setupReactOverride(bad, reload);
    expect(reload).not.toHaveBeenCalled();
    expect(globals.__OMNIGENT_REACT_OVERRIDE).toBeUndefined();
  });
  it("rejects an early import before loading", async () => {
    globals.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
    await expect(setupReactOverride(loaders())).rejects.toThrow("React loaded before the override");
  });
  it("rejects an early import during loading", async () => {
    let resolve!: (value: ReactLoaders) => void;
    const loading = new Promise<ReactLoaders>((done) => {
      resolve = done;
    });
    const result = setupReactOverride(loading);
    globals.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
    resolve(loaders());
    await expect(result).rejects.toThrow("React loaded before the override");
  });
  it("reports an early import even if loading rejects", async () => {
    let reject!: (error: Error) => void;
    const loading = new Promise<ReactLoaders>((_resolve, fail) => {
      reject = fail;
    });
    const result = setupReactOverride(loading);
    globals.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
    reject(new Error("network"));
    await expect(result).rejects.toThrow("React loaded before the override");
  });
  it.each(["evaluation", "dom", "client", "reactIs", "jsx", "jsxDev"] as const)(
    "reloads after a committed %s failure",
    async (failure) => {
      const bad = loaders();
      if (failure === "evaluation")
        bad.jsx = () => {
          throw new Error("evaluation");
        };
      if (failure === "dom") bad.dom = () => ({ version: "18.3.1" });
      if (failure === "client") bad.client = () => ({ version: "18.3.1" });
      if (failure === "reactIs") bad.reactIs = () => ({ isFragment: () => false });
      if (failure === "jsx") bad.jsx = () => ({ jsx: null, Fragment: fragment });
      if (failure === "jsxDev") bad.jsxDev = () => ({ Fragment: fragment });
      const reload = vi.fn();
      void setupReactOverride(bad, reload);
      await vi.waitFor(() => expect(reload).toHaveBeenCalledOnce());
      expect(globals.__OMNIGENT_REACT_OVERRIDE).toMatchObject({ version: "19.3.1" });
    },
  );
});

describe("reloadOnReact18", () => {
  it("stores a session marker before reloading", () => {
    const setItem = vi.fn();
    const reload = vi.fn();
    vi.stubGlobal("sessionStorage", { setItem });
    vi.stubGlobal("location", { href: "https://example.com/path", reload });
    reloadOnReact18();
    expect(setItem).toHaveBeenCalledWith("omnigent:react19-failed", "1");
    expect(reload).toHaveBeenCalledOnce();
  });
  it("uses the URL escape hatch if sessionStorage throws", () => {
    const replace = vi.fn();
    vi.stubGlobal("sessionStorage", {
      setItem: () => {
        throw new Error("blocked");
      },
    });
    vi.stubGlobal("location", { href: "https://example.com/path?other=1", replace });
    reloadOnReact18();
    expect(replace).toHaveBeenCalledWith("https://example.com/path?other=1&react=18");
  });
});
