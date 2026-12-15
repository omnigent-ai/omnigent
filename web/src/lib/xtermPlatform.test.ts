import { runInNewContext } from "node:vm";
import { beforeAll, expect, it } from "vitest";
import { forceBrowserPlatform } from "../../vite.embed.config";
import { bundleModuleAsIife } from "./browserPlatformTestUtils";

let xtermCode: string;
let webglAddonCode: string;

beforeAll(async () => {
  // Explicit .mjs entries: the bare package names resolve to the CJS "main" builds.
  [xtermCode, webglAddonCode] = await Promise.all([
    bundleModuleAsIife({
      entry: "@xterm/xterm/lib/xterm.mjs",
      name: "xtermModule",
      plugins: [forceBrowserPlatform()],
    }),
    bundleModuleAsIife({
      entry: "@xterm/addon-webgl/lib/addon-webgl.mjs",
      name: "webglAddonModule",
      plugins: [forceBrowserPlatform()],
    }),
  ]);
});

// A browserify-style `process` shim: its `title` makes xterm's `"title" in process`
// Node check pass, so only the browser-platform rewrite keeps isMac correct.
const hostProcessShim = { title: "browser", versions: {}, env: {} };

// Loading xterm touches DOM and scheduling globals, so the sandbox borrows the test realm's.
const domGlobals = {
  document: globalThis.document,
  window: globalThis.window,
  queueMicrotask: globalThis.queueMicrotask,
};

// The Windows and Linux rows are guards: they pass before and after the rewrite, and they
// fail a change that makes every platform report Mac.
it.each([
  ["Macintosh", "MacIntel", true],
  ["Windows NT 10.0", "Win32", false],
  ["X11; Linux x86_64", "Linux x86_64", false],
])(
  "uses the %s platform for xterm's rightClickSelectsWord default despite a host process shim",
  (userAgent, platform, isMac) => {
    const { Terminal } = runInNewContext(`${xtermCode}; xtermModule`, {
      ...domGlobals,
      navigator: { userAgent, platform, language: "en-US", maxTouchPoints: 0 },
      process: hostProcessShim,
    });
    expect(new Terminal().options.rightClickSelectsWord).toBe(isMac);
  },
);

it("keeps the WebGL addon's copy of the Node check off the host process", () => {
  const processReads: PropertyKey[] = [];
  const recordingProcess = new Proxy(hostProcessShim, {
    get(target, key) {
      processReads.push(key);
      return Reflect.get(target, key);
    },
    has(target, key) {
      processReads.push(key);
      return Reflect.has(target, key);
    },
  });
  runInNewContext(`${webglAddonCode}; webglAddonModule`, {
    ...domGlobals,
    navigator: {
      userAgent: "Macintosh",
      platform: "MacIntel",
      language: "en-US",
      maxTouchPoints: 0,
    },
    process: recordingProcess,
  });
  expect(processReads).toEqual([]);
});

// lib/xterm.js is the package's CJS build, so bundling it stands in for an upgrade that
// moves the module the rewrite targets.
it("fails the build when a listed package is bundled without its rewritten module", async () => {
  await expect(
    bundleModuleAsIife({
      entry: "@xterm/xterm/lib/xterm.js",
      name: "xtermCjsModule",
      plugins: [forceBrowserPlatform()],
    }),
  ).rejects.toThrow("Bundled /@xterm/xterm/ without /@xterm/xterm/lib/xterm.mjs");
});
