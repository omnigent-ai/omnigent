import { createRequire } from "node:module";
import { runInNewContext } from "node:vm";
import { build } from "vite";
import { beforeAll, expect, it } from "vitest";
import { forceMonacoBrowserPlatform } from "../../vite.embed.config";

const resolveModule = createRequire(import.meta.url);

async function bundleIife(entry: string, name: string): Promise<string> {
  const result = await build({
    configFile: false,
    logLevel: "silent",
    plugins: [forceMonacoBrowserPlatform()],
    build: {
      write: false,
      lib: {
        entry: resolveModule.resolve(entry),
        formats: ["iife"],
        name,
      },
    },
  });
  if (!Array.isArray(result) || result[0].output[0].type !== "chunk") {
    throw new Error(`Expected a bundled ${entry} module`);
  }
  return result[0].output[0].code;
}

let xtermCode: string;
let webglAddonCode: string;

beforeAll(async () => {
  [xtermCode, webglAddonCode] = await Promise.all([
    bundleIife("@xterm/xterm/lib/xterm.mjs", "xtermModule"),
    bundleIife("@xterm/addon-webgl/lib/addon-webgl.mjs", "webglAddonModule"),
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
