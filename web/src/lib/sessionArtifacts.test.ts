// The Session links menu lists links the agent shared, local servers a tool printed, and files
// the agent wrote, newest first and each once.

import { describe, expect, it } from "vitest";

import type { AnyBlock, BlockContext } from "@/lib/blocks";

import { collectSessionArtifacts, MAX_SESSION_ARTIFACTS } from "./sessionArtifacts";

const ctx = {} as BlockContext;

function reply(fullText: string): AnyBlock {
  return { type: "text_done", ctx, fullText, hasCodeBlocks: false };
}

function tools(
  ...executions: { name: string; arguments?: Record<string, unknown>; output?: string | null }[]
): AnyBlock {
  return {
    type: "tool_group",
    ctx,
    iteration: 0,
    executions: executions.map((execution, index) => ({
      name: execution.name,
      arguments: execution.arguments ?? {},
      argsSummary: "",
      callId: `call_${index}`,
      agentName: "agent",
      executedBy: "server",
      output: execution.output ?? null,
    })),
  };
}

describe("collectSessionArtifacts", () => {
  it("lists reply links newest first, named by their markdown text", () => {
    const { links } = collectSessionArtifacts([
      reply("Docs are at https://docs.example.com/guide."),
      reply("The [live dashboard](http://localhost:3004/) is up, see http://localhost:3004/"),
    ]);
    expect(links).toEqual([
      { url: "http://localhost:3004/", label: "live dashboard", local: true },
      { url: "https://docs.example.com/guide", label: "docs.example.com/guide", local: false },
    ]);
  });

  it("keeps a link once at its newest mention and names it from an older one", () => {
    const { links } = collectSessionArtifacts([
      reply("Open the [report](https://example.com/report)"),
      reply("Still at https://example.com/report"),
      reply("Also https://example.com/other"),
    ]);
    expect(links.map((link) => [link.url, link.label])).toEqual([
      ["https://example.com/other", "example.com/other"],
      ["https://example.com/report", "report"],
    ]);
  });

  it("takes only local servers from tool output and opens 0.0.0.0 as localhost", () => {
    const { links } = collectSessionArtifacts([
      tools({
        name: "Bash",
        output:
          "Fetched https://registry.example.com/pkg\n  ➜  Local:   http://localhost:5173/\n  ➜  Network: http://0.0.0.0:3004/",
      }),
      {
        type: "tool_result",
        ctx,
        name: "BashOutput",
        callId: "c",
        agentName: "a",
        output: "at http://127.0.0.1:8000/docs",
      },
    ]);
    expect(links.map((link) => link.url)).toEqual([
      "http://127.0.0.1:8000/docs",
      "http://localhost:5173/",
      "http://localhost:3004/",
    ]);
    expect(links.every((link) => link.local)).toBe(true);
  });

  it("ignores non-web schemes and trailing punctuation", () => {
    const { links } = collectSessionArtifacts([
      reply("See (https://example.com/a), ftp://example.com/b and javascript:alert(1)."),
    ]);
    expect(links.map((link) => link.url)).toEqual(["https://example.com/a"]);
  });

  it("lists files the agent created or wrote, not ones it edited", () => {
    const { files } = collectSessionArtifacts([
      tools(
        { name: "Write", arguments: { file_path: "/ws/docs/plan.md", content: "# Plan" } },
        {
          name: "Edit",
          arguments: { file_path: "/ws/src/app.ts", old_string: "a", new_string: "b" },
        },
      ),
      tools({
        name: "mcp__omnigent__sys_os_write",
        arguments: { path: "/ws/report.html", content: "<p>hi</p>" },
      }),
      tools({
        name: "apply_patch",
        arguments: { changes: [{ path: "notes/todo.md", kind: { type: "add" }, diff: "x" }] },
      }),
    ]);
    expect(files).toEqual([
      { path: "notes/todo.md", label: "todo.md" },
      { path: "/ws/report.html", label: "report.html" },
      { path: "/ws/docs/plan.md", label: "plan.md" },
    ]);
  });

  it("caps each list", () => {
    const many = Array.from({ length: MAX_SESSION_ARTIFACTS + 5 }, (_, index) =>
      reply(`https://example.com/${index}`),
    );
    const { links } = collectSessionArtifacts(many);
    expect(links).toHaveLength(MAX_SESSION_ARTIFACTS);
    expect(links[0].url).toBe(`https://example.com/${MAX_SESSION_ARTIFACTS + 4}`);
  });
});
