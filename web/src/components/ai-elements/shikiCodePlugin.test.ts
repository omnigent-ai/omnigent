import type { HighlightOptions } from "streamdown";
import { describe, expect, it, vi } from "vitest";
import { shikiCodePlugin } from "./shikiCodePlugin";

const shiki = vi.hoisted(() => ({ failNextLoad: false, tokenizeCalls: 0 }));

vi.mock("shiki", async (importOriginal) => {
  const actual = await importOriginal<typeof import("shiki")>();
  return {
    ...actual,
    createHighlighter: async (options: Parameters<typeof actual.createHighlighter>[0]) => {
      if (shiki.failNextLoad) {
        shiki.failNextLoad = false;
        throw new Error("grammar chunk failed to load");
      }
      const highlighter = await actual.createHighlighter(options);
      const { codeToTokens } = highlighter;
      highlighter.codeToTokens = (...args) => {
        shiki.tokenizeCalls += 1;
        return codeToTokens(...args);
      };
      return highlighter;
    },
  };
});

const options = (code: string, language: string): HighlightOptions => ({
  code,
  language: language as HighlightOptions["language"],
  themes: ["github-light", "github-dark"],
});

describe("shikiCodePlugin", () => {
  it("tokenizes a block once when it is requested again while pending", async () => {
    const first = vi.fn();
    const second = vi.fn();
    const block = options("const answer = 42;", "typescript");

    expect(shikiCodePlugin.highlight(block, first)).toBeNull();
    expect(shikiCodePlugin.highlight(block, second)).toBeNull();
    await vi.waitFor(() => expect(second).toHaveBeenCalledOnce(), { timeout: 10_000 });

    expect(first).toHaveBeenCalledExactlyOnceWith(second.mock.calls[0][0]);
    expect(shiki.tokenizeCalls).toBe(1);
  }, 30_000);

  it("retries a language whose highlighter failed to load", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    const block = options("x := 1", "go");
    shiki.failNextLoad = true;
    const failed = vi.fn();
    shikiCodePlugin.highlight(block, failed);
    await vi.waitFor(() => expect(consoleError).toHaveBeenCalledOnce());

    const retried = vi.fn();
    shikiCodePlugin.highlight(block, retried);
    await vi.waitFor(() => expect(retried).toHaveBeenCalledOnce(), { timeout: 10_000 });

    expect(failed).not.toHaveBeenCalled();
    expect(retried.mock.calls[0][0].tokens[0].length).toBeGreaterThan(1);
    consoleError.mockRestore();
  }, 30_000);
});
