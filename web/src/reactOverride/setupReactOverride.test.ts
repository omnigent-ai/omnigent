// Setup publishes React before its dependents, so a failure after commit must reload, not fall back in place.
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
let reload: ReturnType<typeof vi.fn>;
let replace: ReturnType<typeof vi.fn>;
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
  sessionStorage.clear();
  reload = vi.fn();
  replace = vi.fn();
  vi.stubGlobal("location", { href: "https://example.com/path?keep=1", reload, replace });
  window.__OMNIGENT_REACT_VERSION = 19;
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  for (const name of names) Reflect.deleteProperty(globals, name);
  delete window.__OMNIGENT_REACT_VERSION;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  sessionStorage.clear();
});

describe("setupReactOverride", () => {
  it("does nothing unless 19 is selected", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    const react = vi.fn();
    await setupReactOverride({ ...loaders(), react });
    expect(react).not.toHaveBeenCalled();
  });
  it("accepts a production jsx-dev-runtime without jsxDEV", async () => {
    vi.stubEnv("DEV", false);
    await setupReactOverride({ ...loaders(), jsxDev: () => ({ Fragment: fragment }) });
    expect(names.every((name) => globals[name])).toBe(true);
    expect(reload).not.toHaveBeenCalled();
  });
  it("stays on 18 without throwing in production when React loaded first", async () => {
    vi.stubEnv("DEV", false);
    globals.__OMNIGENT_REACT_IS_OVERRIDE = {};
    const react = vi.fn();
    await expect(setupReactOverride({ ...loaders(), react })).resolves.toBeUndefined();
    expect(react).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
  });
  it("commits compatible modules in dependency order", async () => {
    await setupReactOverride(loaders());
    expect(globals.__OMNIGENT_REACT_OVERRIDE).toMatchObject({ version: "19.3.1" });
    expect(names.every((name) => globals[name])).toBe(true);
  });
  it.each(["fetch rejection", "React mismatch"] as const)(
    "falls back before commit on %s",
    async (failure) => {
      const bad = loaders();
      if (failure === "React mismatch") {
        bad.react = () => ({ version: "18.3.1", Fragment: fragment, createElement: () => null });
      }
      await setupReactOverride(
        failure === "fetch rejection" ? Promise.reject(new Error("network")) : bad,
      );
      expect(globals.__OMNIGENT_REACT_OVERRIDE).toBeUndefined();
      expect(sessionStorage.getItem("omnigent:react19-failed")).toBeNull();
      expect(reload).not.toHaveBeenCalled();
    },
  );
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
  it.each([
    "evaluation",
    "dom",
    "dom-prefix",
    "client",
    "client-prefix",
    "reactIs",
    "jsx",
    "jsxDev",
  ] as const)("reloads after a committed %s failure", async (failure) => {
    const bad = loaders();
    if (failure === "evaluation")
      bad.jsx = () => {
        throw new Error("evaluation");
      };
    if (failure === "dom") bad.dom = () => ({ version: "18.3.1" });
    if (failure === "dom-prefix") bad.dom = () => ({ version: "19.3.10" });
    if (failure === "client") bad.client = () => ({ version: "18.3.1" });
    if (failure === "client-prefix") bad.client = () => ({ version: "19.3.10" });
    if (failure === "reactIs") bad.reactIs = () => ({ isFragment: () => false });
    if (failure === "jsx") bad.jsx = () => ({ jsx: null, Fragment: fragment });
    if (failure === "jsxDev") bad.jsxDev = () => ({ Fragment: fragment });
    void setupReactOverride(bad);
    await vi.waitFor(() => expect(reload).toHaveBeenCalledOnce());
    expect(sessionStorage.getItem("omnigent:react19-failed")).toBe("1");
    expect(globals.__OMNIGENT_REACT_OVERRIDE).toMatchObject({ version: "19.3.1" });
  });
  it("uses the URL escape hatch when recovery storage throws", async () => {
    vi.stubGlobal("sessionStorage", {
      setItem: () => {
        throw new Error("blocked");
      },
    });
    const bad = loaders();
    bad.dom = () => ({ version: "19.3.10" });
    void setupReactOverride(bad);
    await vi.waitFor(() =>
      expect(replace).toHaveBeenCalledWith("https://example.com/path?keep=1&react=18"),
    );
    expect(reload).not.toHaveBeenCalled();
  });
});

describe("reloadOnReact18", () => {
  it("stores a session marker before reloading", () => {
    let markerAtReload: string | null = null;
    reload.mockImplementation(() => {
      markerAtReload = sessionStorage.getItem("omnigent:react19-failed");
    });
    reloadOnReact18();
    expect(reload).toHaveBeenCalledOnce();
    expect(markerAtReload).toBe("1");
  });
  it("uses the URL escape hatch if sessionStorage throws", () => {
    vi.stubGlobal("sessionStorage", {
      setItem: () => {
        throw new Error("blocked");
      },
    });
    reloadOnReact18();
    expect(replace).toHaveBeenCalledWith("https://example.com/path?keep=1&react=18");
  });
});
