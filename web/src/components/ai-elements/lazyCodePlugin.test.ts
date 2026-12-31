import type { HighlightOptions } from "streamdown";
import { describe, expect, it, vi } from "vitest";
import { lazyCodePlugin } from "./lazyCodePlugin";

type Highlighted = NonNullable<ReturnType<typeof lazyCodePlugin.highlight>>;

const highlightAsync = (code: string, language: HighlightOptions["language"]) =>
  new Promise<Highlighted>((resolve) => {
    const cached = lazyCodePlugin.highlight(
      { code, language, themes: ["github-light", "github-dark"] },
      resolve,
    );
    if (cached) resolve(cached);
  });

const lineText = (line: Highlighted["tokens"][number]) =>
  line.map((token) => token.content).join("");

describe("lazyCodePlugin — deferred Shiki engine", () => {
  it("satisfies the Streamdown code-highlighter plugin contract", () => {
    expect(lazyCodePlugin.name).toBe("shiki");
    expect(lazyCodePlugin.type).toBe("code-highlighter");
  });

  it("returns default themes synchronously before the engine loads", () => {
    // getThemes() is called on the render path, so it must resolve without
    // waiting for the lazily-imported Shiki plugin module.
    expect(lazyCodePlugin.getThemes()).toEqual(["github-light", "github-dark"]);
  });

  it("returns null on the first highlight and resolves tokens via callback", async () => {
    const result = await new Promise<{ tokens: unknown[][] }>((resolve) => {
      // First call must be non-blocking: null now, real tokens through the
      // callback once the engine finishes loading.
      const immediate = lazyCodePlugin.highlight(
        {
          code: "const answer = 42;",
          language: "typescript",
          themes: ["github-light", "github-dark"],
        },
        (highlighted) => resolve(highlighted),
      );
      expect(immediate).toBeNull();
    });

    expect(Array.isArray(result.tokens)).toBe(true);
    expect(result.tokens.length).toBeGreaterThan(0);
  });

  it("invokes the highlight callback exactly once", async () => {
    const callback = vi.fn();

    lazyCodePlugin.highlight(
      {
        code: "const doubled = 1;",
        language: "typescript",
        themes: ["github-light", "github-dark"],
      },
      callback,
    );

    // Wait past the lazy import + tokenization, then give a couple more
    // microtask/macrotask turns so any stray second invocation would land.
    await vi.waitFor(() => expect(callback).toHaveBeenCalled(), { timeout: 10000 });
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(callback).toHaveBeenCalledTimes(1);
  });

  it("highlights a one-line Go struct with a comment between fields without freezing", async () => {
    await highlightAsync("package main", "go");
    const struct =
      "type Options struct { Name string; Port int; On bool; /* note */ Legacy string }";

    const started = performance.now();
    const result = await highlightAsync(`${struct}\nfunc main() {}`, "go");
    // A JavaScript RegExp backtracks exponentially on this line and blocks the
    // thread, which the test timeout cannot interrupt; bound the elapsed time.
    expect(performance.now() - started).toBeLessThan(5_000);

    expect(result.tokens.map(lineText)).toEqual([struct, "func main() {}"]);
    const keyword = result.tokens[1].find((token) => token.content === "func");
    const plain = result.tokens[1].find((token) => token.content.startsWith("("));
    expect(keyword).toBeDefined();
    expect(plain).toBeDefined();
    expect(keyword?.htmlStyle).not.toEqual(plain?.htmlStyle);
  }, 30_000);

  it("resolves fence aliases and renders unknown languages as plain text", async () => {
    const code = "const answer = 42;";
    const canonical = await highlightAsync(code, "typescript");
    const alias = "TS" as HighlightOptions["language"];
    const unknown = "no-such-language" as HighlightOptions["language"];

    expect(lazyCodePlugin.supportsLanguage(alias)).toBe(true);
    expect(lazyCodePlugin.supportsLanguage(unknown)).toBe(false);
    expect((await highlightAsync(code, alias)).tokens).toEqual(canonical.tokens);
    expect(canonical.tokens[0].length).toBeGreaterThan(1);
    const plain = await highlightAsync(code, unknown);
    expect(plain.tokens.map(lineText)).toEqual([code]);
    expect(plain.tokens[0]).toHaveLength(1);
  }, 30_000);
});
