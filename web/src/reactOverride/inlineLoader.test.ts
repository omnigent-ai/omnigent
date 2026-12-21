import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { runInlineLoader } from "./inlineLoader";

let scriptEvent: "load" | "error";
let appendToHead: typeof document.head.append;
let insertedScripts: HTMLScriptElement[];

beforeEach(() => {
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
});

describe("inline loader", () => {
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
    const running = runInlineLoader(load, vi.fn(), false);
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).not.toBeNull();
    expect(insertedScripts).toHaveLength(1);
    expect(load).toHaveBeenCalledOnce();
    await running;
  });
  it("evaluates the app only once when script and import use the same URL", async () => {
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
      await runInlineLoader(importModule, vi.fn(), false);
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
    const running = runInlineLoader(load, vi.fn(), false);
    await Promise.resolve();
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).toBeNull();
    finishSetup();
    await running;
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).not.toBeNull();
  });
  it("never registers the app when committed setup reloads and remains pending", async () => {
    const reload = vi.fn();
    const load = vi.fn(async () => {
      window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
      reload();
      return { default: new Promise<void>(() => {}) };
    });
    void runInlineLoader(load, reload, false);
    await vi.waitFor(() => expect(reload).toHaveBeenCalledOnce());
    expect(load).toHaveBeenCalledOnce();
    expect(insertedScripts).toHaveLength(0);
  });
  it("does not import React 19 on the default path", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    const load = vi.fn(async (_url: string) => ({}));
    await runInlineLoader(load, vi.fn(), false);
    expect(load).toHaveBeenCalledTimes(1);
    expect(load.mock.calls[0][0]).toMatch(/\/app\.js$/);
  });
  it("does not fetch React 19 after an early import", async () => {
    window.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
    const load = vi.fn(async (_url: string) => ({}));
    await runInlineLoader(load, vi.fn(), false);
    expect(load).toHaveBeenCalledTimes(1);
    expect(load.mock.calls[0][0]).toMatch(/\/app\.js$/);
  });
  it("reports an early import even when fetching the entry fails", async () => {
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/react19.js")) {
        window.__OMNIGENT_REACT_OVERRIDE = { version: "18.3.1" };
        throw new Error("network");
      }
      return {};
    });
    await expect(runInlineLoader(load, vi.fn(), true)).rejects.toThrow(
      "React loaded before the override",
    );
    expect(load).toHaveBeenCalledTimes(2);
  });
  it("starts the app when the meta is missing", async () => {
    document.querySelector('meta[name="omnigent-react19-entry"]')?.remove();
    const load = vi.fn(async (_url: string) => ({}));
    await runInlineLoader(load, vi.fn(), false);
    expect(load).toHaveBeenCalledTimes(1);
    expect(load.mock.calls[0][0]).toMatch(/\/app\.js$/);
  });
  it("starts the app when the entry has no setup promise", async () => {
    const load = vi.fn(async (_url: string) => ({}));
    await runInlineLoader(load, vi.fn(), false);
    expect(load).toHaveBeenCalledTimes(2);
  });
  it("propagates a module script error before commit", async () => {
    delete window.__OMNIGENT_REACT_VERSION;
    scriptEvent = "error";
    const reload = vi.fn();
    await expect(runInlineLoader(async () => ({}), reload, false)).rejects.toThrow(
      "App entry script failed to load",
    );
    expect(reload).not.toHaveBeenCalled();
  });
  it("reloads on a module script error after commit", async () => {
    scriptEvent = "error";
    const reload = vi.fn();
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/react19.js")) {
        window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
        return { default: Promise.resolve() };
      }
      return {};
    });
    await runInlineLoader(load, reload, false);
    expect(reload).toHaveBeenCalledOnce();
  });
  it("propagates an app-entry failure before commit", async () => {
    const reload = vi.fn();
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/app.js")) throw new Error("app failed");
      return { default: Promise.resolve() };
    });
    await expect(runInlineLoader(load, reload, false)).rejects.toThrow("app failed");
    expect(reload).not.toHaveBeenCalled();
  });
  it("reloads when the app entry fails after commit", async () => {
    const reload = vi.fn();
    const load = vi.fn(async (url: string) => {
      if (url.endsWith("/app.js")) throw new Error("app failed");
      window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
      return { default: Promise.resolve() };
    });
    await runInlineLoader(load, reload, false);
    expect(reload).toHaveBeenCalledOnce();
  });
  it("reloads and does not start the app when setup fails after commit", async () => {
    const reload = vi.fn();
    const load = vi.fn(async () => {
      window.__OMNIGENT_REACT_OVERRIDE = { version: "19.3.1" };
      throw new Error("evaluation");
    });
    await runInlineLoader(load, reload, false);
    expect(reload).toHaveBeenCalledOnce();
    expect(load).toHaveBeenCalledOnce();
    expect(document.querySelector('script[type="module"][src$="/app.js"]')).toBeNull();
  });
});
