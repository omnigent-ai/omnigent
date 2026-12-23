import { describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { fetchHarnessCatalog, harnessDisplayName } from "./agentLabels";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

describe("fetchHarnessCatalog", () => {
  it("collects the rows that declare workspace_file_mentions", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        data: [
          {
            id: "claude-sdk",
            label: "Claude SDK",
            capabilities: { workspace_file_mentions: true },
          },
          { id: "codex", label: "Codex", capabilities: { workspace_file_mentions: null } },
          { id: "pi", label: "Pi" },
        ],
      }),
    );

    const catalog = await fetchHarnessCatalog();

    expect(catalog.fileMentionHarnesses).toEqual(new Set(["claude-sdk"]));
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

  it("collects the ACP rows marked model_picker", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      Response.json({
        data: [
          { id: "grok", label: "Grok Build", model_picker: true },
          { id: "jcode", label: "Jcode" },
        ],
      }),
    );

    const catalog = await fetchHarnessCatalog();

    expect(catalog.modelPickerHarnesses).toEqual(new Set(["grok"]));
  });
});
