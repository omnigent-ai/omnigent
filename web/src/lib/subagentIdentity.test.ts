// Reading a spawn call's requested type and model, and comparing model ids across gateways.
import { describe, expect, it } from "vitest";
import {
  isSameModel,
  sessionOwnModel,
  spawnRequestIdentity,
  subagentIdentityText,
} from "./subagentIdentity";

describe("spawnRequestIdentity", () => {
  it.each([
    [
      "Claude Code Task",
      "Task",
      { subagent_type: "general-purpose", model: "haiku", description: "Find auth" },
      { agentType: "general-purpose", model: "haiku" },
    ],
    [
      "Claude Code Agent",
      "Agent",
      { subagent_type: "Explore" },
      { agentType: "Explore", model: null },
    ],
    ["OpenCode task", "task", { subagent_type: "general" }, { agentType: "general", model: null }],
    [
      "Codex spawn_agent",
      "spawn_agent",
      { agent_type: "explorer", model: "gpt-5.4-mini" },
      { agentType: "explorer", model: "gpt-5.4-mini" },
    ],
    [
      "Antigravity spec list",
      "invoke_subagent",
      { subagents: [{ typeName: "research", role: "Reviewer" }] },
      { agentType: "research", model: null },
    ],
    [
      "Omnigent named send",
      "sys_session_send",
      {
        agent: "researcher",
        title: "auth",
        args: { input: "Map auth", model: "claude-sonnet-4-5" },
      },
      { agentType: "researcher", model: "claude-sonnet-4-5" },
    ],
    [
      "Omnigent named send through its MCP server",
      "mcp__omnigent__sys_session_send",
      { agent: "researcher", args: { input: "Map auth", model: "claude-sonnet-4-5" } },
      { agentType: "researcher", model: "claude-sonnet-4-5" },
    ],
    [
      "an Omnigent send whose message looks like options",
      "sys_session_send",
      { agent: "researcher", args: JSON.stringify({ model: "claude-sonnet-4-5" }) },
      { agentType: "researcher", model: null },
    ],
    [
      "inherit is not a model",
      "Task",
      { subagent_type: "Explore", model: "inherit" },
      { agentType: "Explore", model: null },
    ],
  ])("reads %s", (_case, tool, args, expected) => {
    expect(spawnRequestIdentity(tool, args)).toEqual(expected);
  });

  it.each([
    ["a non-spawn tool", "Bash", { command: "ls", model: "x" }],
    ["a tool named like an object method", "constructor", { model: "x" }],
    ["a tool named like the prototype", "__proto__", { model: "x" }],
    ["a tool named toString", "toString", { model: "x" }],
    ["another server's send tool", "mcp__other__sys_session_send", { agent: "x" }],
    ["a send to an existing session", "sys_session_send", { session_id: "conv_1", agent: "x" }],
    ["a spawn naming neither", "Task", { description: "Find auth" }],
  ])("returns null for %s", (_case, tool, args) => {
    expect(spawnRequestIdentity(tool, args)).toBeNull();
  });
});

describe("isSameModel", () => {
  it.each([
    ["databricks-claude-opus-4-8", "claude-opus-4-8", true],
    ["system.ai.claude-opus-4-8[1m]", "Claude-Opus-4-8", true],
    ["anthropic/claude-opus-4-8", "claude-opus-4-8[1m]", true],
    ["claude-haiku-4-5-20251001", "claude-haiku-4-5", true],
    ["claude-haiku-4-5", "claude-opus-4-8", false],
    ["claude-haiku-4-5", null, false],
    [null, "claude-haiku-4-5", false],
  ])("%s vs parent %s → %s", (model, parent, expected) => {
    expect(isSameModel(model, parent)).toBe(expected);
  });
});

describe("sessionOwnModel", () => {
  it("uses a sub-agent's own reported model, not its configured fallback", () => {
    expect(
      sessionOwnModel({
        parentSessionId: "conv_root",
        llmModel: "fallback",
        subagentModel: "haiku",
      }),
    ).toBe("haiku");
    expect(
      sessionOwnModel({ parentSessionId: "conv_root", llmModel: "fallback", subagentModel: null }),
    ).toBeNull();
  });

  it("uses a top-level session's model", () => {
    expect(sessionOwnModel({ parentSessionId: null, llmModel: "opus", subagentModel: null })).toBe(
      "opus",
    );
    expect(sessionOwnModel(undefined)).toBeNull();
  });
});

describe("subagentIdentityText", () => {
  it("joins known parts and drops empty or repeated ones", () => {
    expect(subagentIdentityText(["Claude Code", "general-purpose", "haiku"])).toBe(
      "Claude Code · general-purpose · haiku",
    );
    expect(subagentIdentityText([null, " ", "explorer", "Explorer", "gpt-5.4"])).toBe(
      "explorer · gpt-5.4",
    );
    expect(subagentIdentityText([null, undefined])).toBeNull();
  });
});
