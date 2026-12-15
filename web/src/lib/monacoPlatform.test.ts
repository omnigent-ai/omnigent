import { runInNewContext } from "node:vm";
import { beforeAll, expect, it } from "vitest";
import { forceBrowserPlatform } from "../../vite.embed.config";
import { bundleModuleAsIife } from "./browserPlatformTestUtils";

let code: string;

beforeAll(async () => {
  code = await bundleModuleAsIife({
    entry: "monaco-editor/esm/vs/base/common/platform.js",
    name: "monacoPlatform",
    plugins: [forceBrowserPlatform()],
  });
});

it.each([
  ["Macintosh", 2],
  ["Windows NT 10.0", 1],
  ["X11; Linux x86_64", 3],
])("uses the %s browser platform despite a host process shim", (userAgent, OS) => {
  const context = {
    navigator: { userAgent, language: "en-US" },
    // A host-provided process must never select native bindings in the web embed.
    process: { platform: "linux", versions: { node: "22.0.0" }, env: {} },
  };
  const platform = runInNewContext(`${code}; monacoPlatform`, context);
  expect({ OS: platform.OS, isWeb: platform.isWeb, isNative: platform.isNative }).toEqual({
    OS,
    isWeb: true,
    isNative: false,
  });
});
