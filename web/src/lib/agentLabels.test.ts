import { describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { fetchHarnessCatalog, harnessDisplayName } from "./agentLabels";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

describe("fetchHarnessCatalog", () => {
  it("distinguishes an empty usage list from a server without the capability", async () => {
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json({ data: [] }))
      .mockResolvedValueOnce(Response.json({ data: [], usage_harnesses: [] }));
    expect((await fetchHarnessCatalog()).usageHarnesses).toBeNull();
    expect((await fetchHarnessCatalog()).usageHarnesses).toEqual(new Set());
  });

  it("collects declared capabilities without adding native harnesses to the picker", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        usage_harnesses: ["claude-native"],
        idle_usage_providers: { "claude-sdk": "claude", "claude-native": "claude" },
        data: [
          {
            id: "claude-sdk",
            label: "Claude SDK",
            capabilities: { workspace_file_mentions: true, usage_reporting: true },
          },
          { id: "codex", label: "Codex", capabilities: { workspace_file_mentions: null } },
          { id: "pi", label: "Pi" },
        ],
      }),
    );

    const catalog = await fetchHarnessCatalog();

    expect(catalog.fileMentionHarnesses).toEqual(new Set(["claude-sdk"]));
    expect(catalog.usageHarnesses).toEqual(new Set(["claude-native", "claude-sdk"]));
    expect(catalog.idleUsageProviders).toEqual({
      "claude-sdk": "claude",
      "claude-native": "claude",
    });
    expect(catalog.labels["claude-native"]).toBeUndefined();
    // A server that declares no role modes offers none.
    expect(catalog.factoryRoleModes).toEqual({});
  });

  it("reads each native harness's declared Factory role mode", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        data: [],
        factory_role_modes: { "claude-native": "default", "pi-native": "ask", bad: 1 },
      }),
    );

    const catalog = await fetchHarnessCatalog();

    expect(catalog.factoryRoleModes).toEqual({ "claude-native": "default", "pi-native": "ask" });
  });

  it("collects the rows that declare workspace_trust_preanswered", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        data: [
          {
            id: "claude-native",
            label: "Claude Code",
            capabilities: { workspace_trust_preanswered: true },
          },
          {
            id: "codex-native",
            label: "Codex",
            capabilities: { workspace_trust_preanswered: null },
          },
          { id: "pi-native", label: "Pi" },
        ],
      }),
    );

    const catalog = await fetchHarnessCatalog();

    expect(catalog.workspaceTrustPreAnsweredHarnesses).toEqual(new Set(["claude-native"]));
  });
});

describe("harnessDisplayName", () => {
  it.each([
    ["claude-native", "role-agent", "Claude Code"],
    [null, "claude-native-ui", "Claude Code"],
    ["claude-sdk", "role-agent", "Claude SDK"],
    ["codex-native", null, "Codex"],
    ["future-harness", null, "Future Harness"],
    ["acp:my-agent", null, "My Agent"],
    ["openai-agents", null, "OpenAI Agents"],
    ["  ", "The project's agent", "The project's agent"],
    [null, "custom_agent", "Custom Agent"],
    [null, "The project's agent", "The project's agent"],
    ["constructor", null, "Constructor"],
    [null, null, null],
  ])("labels %s / %s as %s", (harness, name, expected) => {
    expect(harnessDisplayName(harness, name)).toBe(expected);
  });
});
