// Test the inline loader's gating and recovery outcomes.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { runInlineLoader } from "./inlineLoader";
import { reloadOnReact18 } from "./reloadOnReact18";
import { overrideNames } from "./setupReactOverride";

let scriptEvent: "load" | "error";
let appendToHead: typeof document.head.append;
let insertedScripts: HTMLScriptElement[];
let reload: ReturnType<typeof vi.fn>;
let replace: ReturnType<typeof vi.fn>;

beforeEach(() => {
  sessionStorage.clear();
  reload = vi.fn();
  replace = vi.fn();
  vi.stubGlobal("location", { href: "https://example.com/path?keep=1", reload, replace });
  scriptEvent = "load";
  insertedScripts = [];
  appendToHead = document.head.append.bind(document.head);
  vi.spyOn(document.head, "append").mockImplementation((...nodes) => {
    appendToHead(...nodes);
    for (const node of nodes) {
      if (node instanceof HTMLScriptElement) {
        insertedScripts.push(node);
        queueMicrotask(() => node.dispatchEvent(new Event(scriptEvent)));
      }
    }
  });
  document.head.insertAdjacentHTML(
    "beforeend",
    '<link id="omnigent-app-entry" href="/app.js"><meta name="omnigent-react19-entry" content="/react19.js">',
  );
  window.__OMNIGENT_REACT_VERSION = 19;
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  insertedScripts.forEach((script) => script.remove());
  document.getElementById("omnigent-app-entry")?.remove();
  document.querySelector('meta[name="omnigent-react19-entry"]')?.remove();
  delete window.__OMNIGENT_REACT_VERSION;
  delete window.__OMNIGENT_REACT_OVERRIDE;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("inline loader", () => {
  it("checks the same override globals as setup", () => {
    const listed = runInlineLoader.toString().match(/__OMNIGENT_[A-Z_]+_OVERRIDE/g) ?? [];
    expect(new Set(listed)).toEqual(new Set(overrideNames));
  });
  it("registers the app module script before importing the same URL", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    const load = vi.fn(async (url: string) => {
      const script = document.querySelector<HTMLScriptElement>(
        'script[type="module"][src$="/app.js"]',
      );
      expect(script?.src).toBe(url);
      expect(script?.crossOrigin).toBe("anonymous");
      return {};
    });
    const running = runInlineLoader(load, reloadOnReact18, false);
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).not.toBeNull();
    expect(insertedScripts).toHaveLength(1);
    expect(load).toHaveBeenCalledOnce();
    await running;
  });
  it("evaluates the app once when the script and import share a URL in one module cache", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    const counter = "__TEST_APP_ENTRY_EVALUATIONS__";
    const code = `globalThis.${counter} = (globalThis.${counter} ?? 0) + 1; export default {};`;
    const app = document.getElementById("omnigent-app-entry") as HTMLLinkElement;
    app.href = `data:text/javascript,${encodeURIComponent(code)}`;
    const importModule = vi.fn((url: string) => import(/* @vite-ignore */ url));
    vi.mocked(document.head.append).mockImplementation((...nodes) => {
      appendToHead(...nodes);
      for (const node of nodes) {
        if (node instanceof HTMLScriptElement) {
          insertedScripts.push(node);
          void import(/* @vite-ignore */ node.src).then(
            () => node.dispatchEvent(new Event("load")),
            () => node.dispatchEvent(new Event("error")),
          );
        }
      }
    });
    try {
      await runInlineLoader(importModule, reloadOnReact18, false);
      expect(insertedScripts).toHaveLength(1);
      expect(importModule).toHaveBeenCalledOnce();
      expect(importModule).toHaveBeenCalledWith(insertedScripts[0]!.src);
      expect(Reflect.get(globalThis, counter)).toBe(1);
    } finally {
      Reflect.deleteProperty(globalThis, counter);
    }
  });
  it("waits for React 19 setup before registering the app module script", async () => {
    let finishSetup!: () => void;
    const setup = new Promise<void>((resolve) => {
      finishSetup = resolve;
    });
    const load = vi.fn(async (url: string) =>
      url.endsWith("/react19.js") ? { default: setup } : {},
    );
    const running = runInlineLoader(load, reloadOnReact18, false);
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(load).toHaveBeenCalledOnce();
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).toBeNull();
    finishSetup();
    await running;
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).not.toBeNull();
  });
  it("never registers the app when committed setup reloads and remains pending", async () => {
    const load = vi.fn(async () => {
      window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
      reloadOnReact18();
      return { default: new Promise<void>(() => {}) };
    });
    void runInlineLoader(load, reloadOnReact18, false);
    await vi.waitFor(() => expect(reload).toHaveBeenCalledOnce());
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(sessionStorage.getItem("omnigent:react19-failed")).toBe("1");
    expect(load).toHaveBeenCalledOnce();
    expect(insertedScripts).toHaveLength(0);
  });
  it.each(["default", "early import"] as const)("starts on 18 for %s", async (scenario) => {
    if (scenario === "default") delete window.__OMNIGENT_REACT_VERSION;
    else window.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
    const load = vi.fn(async (_url: string) => ({}));
    await runInlineLoader(load, reloadOnReact18, false);
    expect(load).toHaveBeenCalledTimes(1);
    expect(load.mock.calls[0][0]).toMatch(/\/app\.js$/);
    expect(reload).not.toHaveBeenCalled();
  });
  it("reports an early import even when fetching the entry fails", async () => {
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/react19.js")) {
        window.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
        throw new Error("network");
      }
      return {};
    });
    await expect(runInlineLoader(load, reloadOnReact18, true)).rejects.toThrow(
      "React loaded before the override",
    );
    expect(load).toHaveBeenCalledTimes(2);
  });
  it.each(["missing meta", "missing export"] as const)("starts on 18 for %s", async (scenario) => {
    if (scenario === "missing meta")
      document.querySelector('meta[name="omnigent-react19-entry"]')?.remove();
    const load = vi.fn(async (_url: string) => ({}));
    await runInlineLoader(load, reloadOnReact18, false);
    expect(load).toHaveBeenCalledTimes(scenario === "missing meta" ? 1 : 2);
    expect(load.mock.calls.at(-1)?.[0]).toMatch(/\/app\.js$/);
    expect(reload).not.toHaveBeenCalled();
  });
  it("propagates a module script error before commit", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    scriptEvent = "error";
    await expect(runInlineLoader(async () => ({}), reloadOnReact18, false)).rejects.toThrow(
      "App entry script failed to load",
    );
    expect(reload).not.toHaveBeenCalled();
  });
  it("reloads on a module script error after commit", async () => {
    scriptEvent = "error";
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/react19.js")) {
        window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
        return { default: Promise.resolve() };
      }
      return {};
    });
    await runInlineLoader(load, reloadOnReact18, false);
    expect(sessionStorage.getItem("omnigent:react19-failed")).toBe("1");
    expect(reload).toHaveBeenCalledOnce();
  });
  it.each(["before commit", "after commit"] as const)(
    "handles a missing app entry %s",
    async (when) => {
      document.getElementById("omnigent-app-entry")?.remove();
      if (when === "before commit") delete window.__OMNIGENT_REACT_VERSION;
      const load = vi.fn(async () => {
        window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
        return { default: Promise.resolve() };
      });
      const running = runInlineLoader(load, reloadOnReact18, false);
      if (when === "before commit") {
        await expect(running).rejects.toThrow("Missing app entry");
        expect(reload).not.toHaveBeenCalled();
      } else {
        await running;
        expect(sessionStorage.getItem("omnigent:react19-failed")).toBe("1");
        expect(reload).toHaveBeenCalledOnce();
      }
      expect(insertedScripts).toHaveLength(0);
    },
  );
  it("uses the URL escape hatch when recovery storage throws", async () => {
    scriptEvent = "error";
    vi.stubGlobal("sessionStorage", {
      setItem: () => {
        throw new Error("blocked");
      },
    });
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/react19.js")) {
        window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
        return { default: Promise.resolve() };
      }
      return {};
    });
    await runInlineLoader(load, reloadOnReact18, false);
    expect(replace).toHaveBeenCalledWith("https://example.com/path?keep=1&react=18");
    expect(reload).not.toHaveBeenCalled();
  });
  it("propagates an app-entry failure before commit", async () => {
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/app.js")) throw new Error("app failed");
      return { default: Promise.resolve() };
    });
    await expect(runInlineLoader(load, reloadOnReact18, false)).rejects.toThrow("app failed");
    expect(reload).not.toHaveBeenCalled();
  });
  it("reloads when the app entry fails after commit", async () => {
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/app.js")) throw new Error("app failed");
      window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
      return { default: Promise.resolve() };
    });
    await runInlineLoader(load, reloadOnReact18, false);
    expect(sessionStorage.getItem("omnigent:react19-failed")).toBe("1");
    expect(reload).toHaveBeenCalledOnce();
  });
  it("reloads and does not start the app when setup fails after commit", async () => {
    const load = vi.fn(async () => {
      window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
      throw new Error("evaluation");
    });
    await runInlineLoader(load, reloadOnReact18, false);
    expect(sessionStorage.getItem("omnigent:react19-failed")).toBe("1");
    expect(reload).toHaveBeenCalledOnce();
    expect(load).toHaveBeenCalledOnce();
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).toBeNull();
  });
});
