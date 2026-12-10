// The Session links menu lists links the agent shared, local servers a tool printed, and files
// the agent wrote, newest first and each once.

import { describe, expect, it } from "vitest";

import type { AnyBlock, BlockContext } from "@/lib/blocks";

import { collectSessionArtifacts, MAX_SESSION_ARTIFACTS } from "./sessionArtifacts";

const ctx = {} as BlockContext;

function reply(fullText: string): AnyBlock {
  return { type: "text_done", ctx, fullText, hasCodeBlocks: false };
}

interface Call {
  name: string;
  arguments?: Record<string, unknown>;
  output?: string | null;
}

function tools(...executions: Call[]): AnyBlock {
  return toolsIn(ctx, ...executions);
}

function toolsIn(context: BlockContext, ...executions: Call[]): AnyBlock {
  return {
    type: "tool_group",
    ctx: context,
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

  it("names a link by its newest markdown text", () => {
    const { links } = collectSessionArtifacts([
      reply("[Old name](https://example.com/report)"),
      reply("[Recent name](https://example.com/report)"),
      reply("https://example.com/report"),
      reply("[First](https://example.com/one) then [Second](https://example.com/one)"),
    ]);
    expect(links.map((link) => link.label)).toEqual(["Second", "Recent name"]);
  });

  it("keeps parentheses a URL opens and counts a link's text only as that link", () => {
    const { links } = collectSessionArtifacts([
      reply(
        "See https://en.example.org/wiki/Foo_(bar) and [Baz](https://en.example.org/wiki/Baz_(qux)), " +
          "or [https://example.com/shown](https://example.com/real)",
      ),
    ]);
    expect(links.map((link) => [link.url, link.label])).toEqual([
      ["https://en.example.org/wiki/Foo_(bar)", "en.example.org/wiki/Foo_(bar)"],
      ["https://en.example.org/wiki/Baz_(qux)", "Baz"],
      ["https://example.com/real", "https://example.com/shown"],
    ]);
  });

  it("takes only local servers from tool output and opens 0.0.0.0 as localhost", () => {
    const { links } = collectSessionArtifacts([
      tools({
        name: "Bash",
        output:
          "Fetched https://registry.example.com/pkg\n  ➜  Local:   http://localhost:5173/\n  ➜  Network: http://0.0.0.0:3004/",
      }),
      tools({
        name: "Bash",
        output:
          "Serving on http://[::]:8080/ and [preview](http://[::1]:3000/), docs http://[::1].",
      }),
      {
        type: "tool_result",
        ctx,
        name: "BashOutput",
        callId: "c",
        agentName: "a",
        output: "at http://127.0.0.1:8000/docs and http://127.0.1.1:9000/",
      },
    ]);
    expect(links.map((link) => link.url)).toEqual([
      "http://127.0.0.1:8000/docs",
      "http://127.0.1.1:9000/",
      "http://localhost:8080/",
      "http://[::1]:3000/",
      "http://[::1]/",
      "http://localhost:5173/",
      "http://localhost:3004/",
    ]);
    expect(links.every((link) => link.local)).toBe(true);
  });

  it("ignores non-web schemes and trailing punctuation", () => {
    const { links } = collectSessionArtifacts([
      reply(
        "See (https://example.com/a), ftp://example.com/b, javascript:alert(1) " +
          "and https://user:secret@example.com/c.",
      ),
    ]);
    expect(links.map((link) => link.url)).toEqual(["https://example.com/a"]);
  });

  it("lists files the agent created or wrote, not ones it edited", () => {
    const { files } = collectSessionArtifacts([
      tools(
        {
          name: "Write",
          arguments: { file_path: "/ws/docs/plan.md", content: "# Plan" },
          output: "File created successfully at: /ws/docs/plan.md",
        },
        {
          name: "Edit",
          arguments: { file_path: "/ws/src/app.ts", old_string: "a", new_string: "b" },
          output: "The file /ws/src/app.ts has been updated.",
        },
      ),
      tools({
        name: "mcp__omnigent__sys_os_write",
        arguments: { path: "/ws/report.html", content: "<p>hi</p>" },
        output: '{"bytes_written": 9, "created": true}',
      }),
      tools({
        name: "apply_patch",
        arguments: { changes: [{ path: "notes/todo.md", kind: { type: "add" }, diff: "x" }] },
        output: "File change applied.\nadd notes/todo.md",
      }),
    ]);
    expect(files).toEqual([
      { path: "notes/todo.md", label: "todo.md" },
      { path: "/ws/report.html", label: "report.html" },
      { path: "/ws/docs/plan.md", label: "plan.md" },
    ]);
  });

  it("lists a write only once it succeeded, including a result stored apart from its call", () => {
    const write = (path: string, output: string | null): Call => ({
      name: "Write",
      arguments: { file_path: path, content: "x" },
      output,
    });
    const reloaded = { responseId: "resp_1" } as BlockContext;
    const { files } = collectSessionArtifacts([
      tools(write("/ws/pending.md", null)),
      tools(write("/ws/denied.md", "Error: EACCES: permission denied, open '/ws/denied.md'")),
      tools({
        name: "sys_os_write",
        arguments: { path: "/ws/refused.md", content: "x" },
        output: '{"error": "path is outside the workspace"}',
      }),
      tools({
        name: "apply_patch",
        arguments: { changes: [{ path: "rejected.md", kind: { type: "add" }, diff: "x" }] },
        output: "apply_patch verification failed: file already exists",
      }),
      // Codex reports a declined or failed change with the same per-file lines as a success,
      // and older runners sent those lines with no status at all.
      tools({
        name: "apply_patch",
        arguments: { changes: [{ path: "declined.md", kind: { type: "add" }, diff: "x" }] },
        output: "Error: File change ended with status declined.\nadd declined.md",
      }),
      tools({
        name: "apply_patch",
        arguments: { changes: [{ path: "unknown.md", kind: { type: "add" }, diff: "x" }] },
        output: "add unknown.md",
      }),
      toolsIn(reloaded, write("/ws/reloaded.md", null)),
      {
        type: "tool_result",
        ctx: reloaded,
        name: "",
        callId: "call_0",
        agentName: "agent",
        output: "File created successfully at: /ws/reloaded.md",
      },
    ]);
    expect(files.map((file) => file.path)).toEqual(["/ws/reloaded.md"]);
  });

  it("drops a file a later patch deleted and lists a renamed one under its new name", () => {
    const { files } = collectSessionArtifacts([
      tools(
        {
          name: "Write",
          arguments: { file_path: "gone.md", content: "x" },
          output: "Wrote file successfully",
        },
        {
          name: "Write",
          arguments: { file_path: "old.md", content: "x" },
          output: "Wrote file successfully",
        },
        {
          name: "Write",
          arguments: { file_path: "kept.md", content: "x" },
          output: "Wrote file successfully",
        },
      ),
      tools({
        name: "apply_patch",
        arguments: {
          changes: [
            { path: "gone.md", kind: { type: "delete" }, diff: "x" },
            { path: "old.md", kind: { type: "update", move_path: "new.md" }, diff: "" },
          ],
        },
        output: "File change applied.\ndelete gone.md\nupdate old.md",
      }),
      tools({
        name: "apply_patch",
        arguments: { changes: [{ path: "gone.md", kind: { type: "add" }, diff: "y" }] },
        output: "File change applied.\nadd gone.md",
      }),
    ]);
    expect(files.map((file) => file.path)).toEqual(["gone.md", "kept.md", "new.md"]);
  });

  it("names files that share a name by their path", () => {
    const write = (path: string): Call => ({
      name: "Write",
      arguments: { file_path: path, content: "x" },
      output: "Wrote file successfully",
    });
    const { files } = collectSessionArtifacts([
      tools(write("/ws/src/index.ts"), write("/ws/test/index.ts"), write("/ws/README.md")),
    ]);
    expect(files.map((file) => file.label)).toEqual([
      "README.md",
      "/ws/test/index.ts",
      "/ws/src/index.ts",
    ]);
  });

  it("lists a file once however its path is spelled", () => {
    const write = (path: string): Call => ({
      name: "Write",
      arguments: { file_path: path, content: "x" },
      output: "Wrote file successfully",
    });
    const workspacePath = (path: string) => path.replace(/^\/ws\//, "");
    const { files } = collectSessionArtifacts(
      [
        tools(write("/ws/docs/plan.md"), write("/ws/gone.md")),
        tools(write("docs/plan.md")),
        tools({
          name: "apply_patch",
          arguments: { changes: [{ path: "gone.md", kind: { type: "delete" }, diff: "" }] },
          output: "File change applied.\ndelete gone.md",
        }),
      ],
      workspacePath,
    );
    expect(files).toEqual([{ path: "docs/plan.md", label: "plan.md" }]);
  });

  it("reads only the first 200,000 characters of one reply", () => {
    const filler = "x".repeat(200_000);
    const { links } = collectSessionArtifacts([
      reply(`https://example.com/early ${filler} https://example.com/late`),
    ]);
    expect(links.map((link) => link.url)).toEqual(["https://example.com/early"]);
  });

  it("caps each list, keeping the newest", () => {
    const extra = MAX_SESSION_ARTIFACTS + 5;
    const { links } = collectSessionArtifacts(
      Array.from({ length: extra }, (_, index) => reply(`https://example.com/${index}`)),
    );
    expect(links).toHaveLength(MAX_SESSION_ARTIFACTS);
    expect(links[0].url).toBe(`https://example.com/${extra - 1}`);

    const { files } = collectSessionArtifacts(
      Array.from({ length: extra }, (_, index) =>
        tools({
          name: "Write",
          arguments: { file_path: `/ws/${index}.md`, content: "x" },
          output: "Wrote file successfully",
        }),
      ),
    );
    expect(files).toHaveLength(MAX_SESSION_ARTIFACTS);
    expect(files[0].path).toBe(`/ws/${extra - 1}.md`);
  });
});
