// Guards the fenced-block format the server writes and the chat reads as a Factory card.
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  MANDATE_PROPOSAL_FENCE,
  parseFactoryFence,
  QUESTION_FENCE,
  QUESTION_FENCE_QUESTION_MAX_CHARS,
  QUESTION_FENCE_SUGGESTION_MAX_CHARS,
  TEAM_FENCE,
  TEAM_FENCE_MAX_ROLES,
  TEAM_FENCE_SUMMARY_MAX_CHARS,
  TEAM_FENCE_TITLE_MAX_CHARS,
} from "./factoryFences";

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

// The setup-project skill writes this block; a change here must change the skill too.
describe("a factory-team block", () => {
  const engineer = "a".repeat(32);
  const reviewer = "b".repeat(32);
  const team = (value: unknown) => parseFactoryFence("factory-team", JSON.stringify(value));

  it("pins its info string and limits", () => {
    expect({
      fence: TEAM_FENCE,
      title: TEAM_FENCE_TITLE_MAX_CHARS,
      summary: TEAM_FENCE_SUMMARY_MAX_CHARS,
      roles: TEAM_FENCE_MAX_ROLES,
    }).toEqual({ fence: "factory-team", title: 80, summary: 120, roles: 20 });
  });

  it("reads the title and each role's id and summary, ignoring unknown keys", () => {
    expect(
      team({
        title: "  Your team is ready ",
        version: 2,
        roles: [
          { id: "orchestrator", summary: "Coordinates the project", name: "Not from here" },
          { id: engineer, summary: "Builds the feature 🚀" },
        ],
      }),
    ).toEqual({
      kind: "team",
      title: "Your team is ready",
      roles: [
        { id: "orchestrator", summary: "Coordinates the project" },
        { id: engineer, summary: "Builds the feature 🚀" },
      ],
    });
    for (const title of [undefined, null]) {
      expect(team({ title, roles: [{ id: reviewer, summary: "x" }] })).toEqual({
        kind: "team",
        roles: [{ id: reviewer, summary: "x" }],
      });
    }
  });

  // Each emoji is two UTF-16 units, so this only fits if characters are what's counted.
  it("counts a summary's characters, so the limit itself still fits", () => {
    const longest = "🚀".repeat(TEAM_FENCE_SUMMARY_MAX_CHARS);
    expect(team({ roles: [{ id: engineer, summary: longest }] })).not.toBeNull();
    expect(team({ roles: [{ id: engineer, summary: `${longest}🚀` }] })).toBeNull();
  });

  const role = { id: engineer, summary: "Builds the feature" };
  const roles = (count: number) =>
    Array.from({ length: count }, (_, index) => ({
      ...role,
      id: index.toString(16).padStart(32, "0"),
    }));

  it("takes up to its limit of roles", () => {
    const most = roles(TEAM_FENCE_MAX_ROLES);
    expect(team({ roles: most })).toEqual({ kind: "team", roles: most });
  });

  it.each([
    ["invalid JSON", "roles: []"],
    ["a list", JSON.stringify([role])],
    ["no roles", JSON.stringify({ roles: [] })],
    ["too many roles", JSON.stringify({ roles: roles(TEAM_FENCE_MAX_ROLES + 1) })],
    ["a short id", JSON.stringify({ roles: [{ ...role, id: "abc" }] })],
    ["an uppercase id", JSON.stringify({ roles: [{ ...role, id: "A".repeat(32) }] })],
    ["the same role twice", JSON.stringify({ roles: [role, role] })],
    ["no summary", JSON.stringify({ roles: [{ id: engineer }] })],
    ["a blank summary", JSON.stringify({ roles: [{ ...role, summary: "  " }] })],
    ["a long summary", JSON.stringify({ roles: [{ ...role, summary: "x".repeat(121) }] })],
    ["a summary on two lines", JSON.stringify({ roles: [{ ...role, summary: "One\nTwo" }] })],
    ["a line separator", JSON.stringify({ roles: [{ ...role, summary: "One\u2028Two" }] })],
    ["a paragraph separator", JSON.stringify({ roles: [{ ...role, summary: "One\u2029Two" }] })],
    ["a title that isn't text", JSON.stringify({ title: 3, roles: [role] })],
    ["a long title", JSON.stringify({ title: "x".repeat(81), roles: [role] })],
  ])("keeps a block with %s as code", (_case, body) => {
    expect(parseFactoryFence("factory-team", body)).toBeNull();
  });
});

// The setup-project skill writes this block; a change here must change the skill too.
describe("a factory-question block", () => {
  const question = (body: string) => parseFactoryFence("factory-question", body);

  it("reads the question and its suggested answer, in any case, ignoring blank lines", () => {
    expect(
      question("\nquestion:  Who is it for? \n\nSUGGESTED ANSWER: Owners: new ones first.\n"),
    ).toEqual({
      kind: "question",
      question: "Who is it for?",
      suggestion: "Owners: new ones first.",
    });
    expect(question("Question: Who is it for?")).toEqual({
      kind: "question",
      question: "Who is it for?",
    });
  });

  it("ignores keys it doesn't know, which a newer skill may add", () => {
    expect(question("Topic: Goal\nQuestion: Who is it for?\nSuggested answer: Owners")).toEqual({
      kind: "question",
      question: "Who is it for?",
      suggestion: "Owners",
    });
  });

  it("counts characters, so the limits themselves still fit", () => {
    const longest = "🚀".repeat(QUESTION_FENCE_QUESTION_MAX_CHARS);
    expect(question(`Question: ${longest}`)).not.toBeNull();
    expect(question(`Question: ${longest}🚀`)).toBeNull();
    const suggestion = "x".repeat(QUESTION_FENCE_SUGGESTION_MAX_CHARS);
    expect(question(`Question: Q?\nSuggested answer: ${suggestion}`)).not.toBeNull();
    expect(question(`Question: Q?\nSuggested answer: ${suggestion}x`)).toBeNull();
  });

  it.each([
    ["no question", "Suggested answer: Owners"],
    ["a blank question", "Question:   \nSuggested answer: Owners"],
    ["a blank suggested answer", "Question: Who is it for?\nSuggested answer:"],
    ["the question twice", "Question: Who?\nQuestion: Why?"],
    ["a question on two lines", "Question: Who is it\nfor?"],
    [
      "a question wrapped onto a field-like line",
      "Question: Which services, for\nexample: billing?",
    ],
    ["a line that isn't a field", "Question: Who is it for?\n- Owners"],
    ["a control character", "Question: Who\u0007?"],
  ])("keeps a block with %s as code", (_case, body) => {
    expect(question(body)).toBeNull();
  });
});

// The Lead ends /setup-project with these blocks, so the skill's examples must read as cards.
describe("the setup-project skill's closing blocks", () => {
  const skill = readFileSync(
    path.resolve(
      path.dirname(fileURLToPath(import.meta.url)),
      "../../../omnigent/resources/skills/setup-project/SKILL.md",
    ),
    "utf8",
  );
  const blocks = [...skill.matchAll(/^ *```(factory-[a-z-]+)\n([\s\S]*?)\n *```$/gm)].map(
    ([, language, body]) => ({ language: language!, body: body! }),
  );
  // What the Lead puts in place of each placeholder: a role's and a proposal's ids, and a line.
  const filled = (body: string) =>
    body
      .replaceAll("<role id>", "a".repeat(32))
      .replaceAll("<what this role does>", "Builds the feature")
      .replaceAll("<proposal id>", "b".repeat(32))
      .replaceAll("<the question>", "Who is the project for?")
      .replaceAll("<your answer>", "New owners");

  it("asks with the question block, then shows the team and the mandate proposal", () => {
    expect(blocks.map(({ language }) => language)).toEqual([
      QUESTION_FENCE,
      TEAM_FENCE,
      MANDATE_PROPOSAL_FENCE,
    ]);
  });

  it("reads each block as its card once the placeholders are filled in", () => {
    for (const { language, body } of blocks) {
      expect(filled(body), language).not.toMatch(/<[^>]*>/);
      expect(parseFactoryFence(language, filled(body)), language).not.toBeNull();
    }
  });
});

describe("a factory-work-rules-proposal block", () => {
  it("loads a work rules proposal by id", () => {
    expect(parseFactoryFence("factory-work-rules-proposal", JSON.stringify({ id: ID }))).toEqual({
      kind: "work-rules-proposal",
      proposalId: ID,
    });
  });
  it.each(["{}", "[]", "not json", '{"id":"../other"}', '{"id":42}'])(
    "keeps invalid input as code: %s",
    (body) => {
      expect(parseFactoryFence("factory-work-rules-proposal", body)).toBeNull();
    },
  );
});
