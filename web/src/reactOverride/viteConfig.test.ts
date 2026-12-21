import type { ConfigEnv, UserConfig } from "vite";
import { afterEach, describe, expect, it, vi } from "vitest";

import { replaceAppEntryScript, withReactOverride } from "../../vite.reactOverride";

const config: UserConfig = { resolve: { alias: { "@": "/src" } } };
const build: ConfigEnv = { command: "build", mode: "production" };

afterEach(() => vi.unstubAllEnvs());

describe("withReactOverride", () => {
  it("returns the original config in test mode without resolving packages", () => {
    vi.stubEnv("VITEST", "");
    expect(withReactOverride(config, { ...build, mode: "test" }, "/missing-web-dir")).toBe(config);
  });

  it.each(["true", ""])("returns the original config when VITEST is %j", (value) => {
    vi.stubEnv("VITEST", value);
    expect(withReactOverride(config, build, "/missing-web-dir")).toBe(config);
  });
});

describe("replaceAppEntryScript", () => {
  it.each([
    { command: "serve" as const, url: "/src/main.tsx", crossorigin: "" },
    { command: "build" as const, url: "./assets/index-test.js", crossorigin: " crossorigin" },
  ])(
    "replaces the canonical $command entry and preserves other scripts",
    ({ command, url, crossorigin }) => {
      const entry = `<script type="module"${crossorigin} src="${url}"></script>`;
      const other = '<script type="module" src="/other.js"></script >';
      expect(replaceAppEntryScript(`${other}${entry}`, url, command, "replacement")).toBe(
        `${other}replacement`,
      );
    },
  );
  it("fails closed on missing, duplicate, and noncanonical entries", () => {
    const url = "/src/main.tsx";
    const entry = `<script type="module" src="${url}"></script>`;
    expect(() => replaceAppEntryScript("", url, "serve", "replacement")).toThrow();
    expect(() => replaceAppEntryScript(entry + entry, url, "serve", "replacement")).toThrow();
    expect(() =>
      replaceAppEntryScript(entry.replace("</script>", "</script >"), url, "serve", "replacement"),
    ).toThrow();
    expect(() =>
      replaceAppEntryScript(
        entry + entry.replace("</script>", "</script >"),
        url,
        "serve",
        "replacement",
      ),
    ).toThrow();
    expect(() =>
      replaceAppEntryScript(`${entry}<script src='${url}'></script>`, url, "serve", "replacement"),
    ).toThrow();
  });
});
