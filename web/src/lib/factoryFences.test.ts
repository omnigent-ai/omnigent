// Guards the fenced-block format the server writes and the chat reads as a Factory card.
import { describe, expect, it } from "vitest";
import { MANDATE_PROPOSAL_FENCE, parseFactoryFence } from "./factoryFences";

// The server writes this exact block (tests/server/test_factory_beta_mandates.py pins it too).
const ID = "0123456789abcdef0123456789abcdef";

describe("parseFactoryFence", () => {
  it("reads a mandate proposal block as the server writes it", () => {
    expect(MANDATE_PROPOSAL_FENCE).toBe("factory-mandate-proposal");
    expect(parseFactoryFence("factory-mandate-proposal", `{"id": "${ID}"}\n`)).toEqual({
      kind: "mandate-proposal",
      proposalId: ID,
    });
  });

  it("ignores keys it doesn't know, which a newer server may add", () => {
    expect(
      parseFactoryFence("factory-mandate-proposal", `{"id": "${ID}", "summary": "Ship daily."}`),
    ).toEqual({ kind: "mandate-proposal", proposalId: ID });
  });

  it.each([
    ["another info string", "json", `{"id": "${ID}"}`],
    ["no info string", "", `{"id": "${ID}"}`],
    ["invalid JSON", "factory-mandate-proposal", `{"id": "${ID}"`],
    ["an array", "factory-mandate-proposal", `["${ID}"]`],
    ["a bare id", "factory-mandate-proposal", `"${ID}"`],
    ["no id", "factory-mandate-proposal", "{}"],
    ["a numeric id", "factory-mandate-proposal", '{"id": 42}'],
    ["a short id", "factory-mandate-proposal", `{"id": "${ID.slice(1)}"}`],
    ["an uppercase id", "factory-mandate-proposal", `{"id": "${ID.toUpperCase()}"}`],
    ["a path in the id", "factory-mandate-proposal", `{"id": "../${ID.slice(3)}"}`],
  ])("keeps a block with %s as code", (_case, language, body) => {
    expect(parseFactoryFence(language, body)).toBeNull();
  });
});
