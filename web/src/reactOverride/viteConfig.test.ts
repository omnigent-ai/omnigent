// Test Vite override configuration and entry rewriting.
import type { ConfigEnv, UserConfig } from "vite";
import { afterEach, describe, expect, it, vi } from "vitest";

import { isWithinPath, replaceAppEntryScript, withReactOverride } from "../../vite.reactOverride";

const config: UserConfig = { resolve: { alias: { "@": "/src" } } };
const build: ConfigEnv = { command: "build", mode: "production" };

afterEach(() => vi.unstubAllEnvs());

describe("withReactOverride", () => {
  it("returns the original config in test mode when VITEST is absent", () => {
    vi.stubEnv("VITEST", undefined);
    expect(withReactOverride(config, { ...build, mode: "test" }, "/missing-web-dir")).toBe(config);
  });

  it.each(["true", ""])("returns the original config when VITEST is %j", (value) => {
    vi.stubEnv("VITEST", value);
    expect(withReactOverride(config, build, "/missing-web-dir")).toBe(config);
  });

  it("merges the real build inputs, aliases and override plugins", () => {
    vi.stubEnv("VITEST", undefined);
    const merged = withReactOverride(config, build, process.cwd());
    const aliases = merged.resolve?.alias;
    expect(Array.isArray(aliases)).toBe(true);
    if (!Array.isArray(aliases)) throw new Error("Expected alias list");
    const react = aliases.findIndex((alias) => String(alias.find) === "/^react$/");
    const appAlias = aliases.findIndex((alias) => alias.find === "@");
    expect(react).toBeGreaterThanOrEqual(0);
    expect(react).toBeLessThan(appAlias);
    expect(aliases[react]?.replacement).toMatch(/\/src\/reactOverride\/shims\/react\.cjs$/);
    expect(merged.build?.rollupOptions?.input).toEqual({
      index: expect.stringMatching(/\/index\.html$/),
      react19: expect.stringMatching(/\/src\/reactOverride\/react19Entry\.ts$/),
    });
    expect(merged.build?.rollupOptions?.preserveEntrySignatures).toBe("allow-extension");
    expect(merged.plugins).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ name: "react19-internal-aliases" }),
        expect.objectContaining({ name: "check-react-chunks" }),
        expect.objectContaining({ name: "hold-app-in-html" }),
      ]),
    );
  });
});

describe("isWithinPath", () => {
  it("matches Windows module IDs against normalized package roots", () => {
    expect(isWithinPath("C:\\x\\node_modules\\react\\index.js", "C:/x/node_modules/react")).toBe(
      true,
    );
    expect(
      isWithinPath("C:\\x\\node_modules\\react-dom\\index.js", "C:/x/node_modules/react"),
    ).toBe(false);
  });
});

describe("replaceAppEntryScript", () => {
  const replacement = (entryUrl: string) => `<link href="${entryUrl}">`;

  it.each([
    { command: "serve" as const, url: "/src/main.tsx", suffix: "", crossorigin: "" },
    {
      command: "serve" as const,
      url: "/src/main.tsx",
      suffix: "?t=1760000000000",
      crossorigin: "",
    },
    {
      command: "build" as const,
      url: "./assets/index-test.js",
      suffix: "",
      crossorigin: " crossorigin",
    },
  ])(
    "replaces the canonical $command entry ($url$suffix) and preserves other scripts",
    ({ command, url, suffix, crossorigin }) => {
      const entry = `<script type="module"${crossorigin} src="${url}${suffix}"></script>`;
      const other = '<script type="module" src="/other.js"></script >';
      expect(replaceAppEntryScript(`${other}${entry}`, url, command, replacement)).toBe(
        `${other}<link href="${url}${suffix}">`,
      );
    },
  );
  it("fails closed on missing, duplicate, and noncanonical entries", () => {
    const url = "/src/main.tsx";
    const entry = `<script type="module" src="${url}"></script>`;
    expect(() => replaceAppEntryScript("", url, "serve", replacement)).toThrow();
    expect(() => replaceAppEntryScript(entry + entry, url, "serve", replacement)).toThrow();
    expect(() =>
      replaceAppEntryScript(entry.replace("</script>", "</script >"), url, "serve", replacement),
    ).toThrow();
    expect(() =>
      replaceAppEntryScript(
        entry + entry.replace("</script>", "</script >"),
        url,
        "serve",
        replacement,
      ),
    ).toThrow();
    expect(() =>
      replaceAppEntryScript(`${entry}<script src='${url}'></script>`, url, "serve", replacement),
    ).toThrow();
  });
});
