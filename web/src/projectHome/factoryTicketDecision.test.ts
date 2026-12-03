import { describe, expect, it } from "vitest";
import {
  askAudience,
  askRecommendation,
  decisionComment,
  decisionOptions,
  questionStem,
  waitingOnText,
} from "./factoryTicketDecision";

const LETTERED = [
  "Which rollout should we use?",
  "A. Factory only (recommended). The Lead files the tickets.",
  "B. Everywhere: every project gets it.",
  "I recommend A: it matches the web view.",
].join("\n");

describe("decision options", () => {
  it.each([
    ["lettered choices", LETTERED, ["A. Factory only (recommended)", "B. Everywhere"]],
    [
      "named choices",
      "Pick one?\nOption 1: Keep it\nOption 2: Drop it",
      ["Option 1: Keep it", "Option 2: Drop it"],
    ],
    [
      "numbered choices the ask says to reply with",
      "Reply with 1 or 2\n1. Keep\n2. Drop",
      ["1. Keep", "2. Drop"],
    ],
    ["a yes-or-no question", "Ship it now, yes or no?", ["Yes", "No"]],
    ["a numbered plan, which isn't a choice", "Plan?\n1. Build\n2. Test", []],
    [
      "a plan beside an incidental number",
      "Should we choose 2 reviewers for this plan?\n1. Build\n2. Test",
      [],
    ],
    ["a single option", "Which?\nA. Only this", []],
    ["a statement with no question", "A. One\nB. Two", []],
  ])("reads %s", (_name, question, labels) => {
    expect(decisionOptions(question).map((option) => option.label)).toEqual(labels);
  });

  it("keeps an option's detail apart from its label, and its whole text", () => {
    expect(decisionOptions(LETTERED)[0]).toEqual({
      label: "A. Factory only (recommended)",
      detail: "The Lead files the tickets.",
      text: "A. Factory only (recommended). The Lead files the tickets.",
    });
  });

  it("keeps the words that tell long options apart, and posts them", () => {
    const options = decisionOptions(
      [
        "Which rollout?",
        "A. Deploy the updated authentication flow to production after review by the owner",
        "B. Deploy the updated authentication flow to production after review by the engineer",
      ].join("\n"),
    );
    expect(options.map((option) => option.label)).toEqual([
      "A. Deploy the updated authentication flow to production after review by the owner",
      "B. Deploy the updated authentication flow to production after review by the engineer",
    ]);
    expect(decisionComment(options[1])).toBe(
      "Decision: B. Deploy the updated authentication flow to production after review by the engineer",
    );
  });

  it.each([
    "Should we choose 2 reviewers for this plan?\n1. Build\n2. Test",
    "Choose a number of reviewers?\n1. Build\n2. Test",
  ])("keeps a plan beside a number whole, with no buttons: %s", (question) => {
    expect(decisionOptions(question)).toEqual([]);
    expect(questionStem(question, null, true)).toBe(question);
  });

  it("keeps a question that is worded as the instruction", () => {
    const question = "Choose A or B for the rollout?\nA. Staged\nB. All at once";
    expect(questionStem(question, null, true)).toBe("Choose A or B for the rollout?");
  });

  it("hides a reply-with line for lettered choices that became buttons", () => {
    expect(questionStem("Which one?\nA. Keep\nB. Drop\nReply with A or B", null, true)).toBe(
      "Which one?",
    );
  });

  it("hides any reply-with-a-number line when its choices become buttons", () => {
    const question = "Which one?\nAnswer with 1 or 2\n1. Keep\n2. Drop";
    expect(decisionOptions(question).map((option) => option.label)).toEqual(["1. Keep", "2. Drop"]);
    expect(questionStem(question, null, true)).toBe("Which one?");
  });

  it("doesn't read a question that starts with Recommended as a recommendation", () => {
    const question = "Recommended reviewers for this PR?\nA. Ann\nB. Bo";
    expect(askRecommendation(question, decisionOptions(question))).toBeNull();
    expect(questionStem(question, null, true)).toBe("Recommended reviewers for this PR?");
  });

  it("names the recommended option and leaves its line out of the question", () => {
    const options = decisionOptions("Which?\nA. One\nB. Two\nRecommended: B, it's simpler.");
    const recommendation = askRecommendation(
      "Which?\nA. One\nB. Two\nRecommended: B, it's simpler.",
      options,
    );
    expect(recommendation).toMatchObject({ text: "B, it's simpler.", label: "B. Two" });
    expect(
      questionStem(
        "Which?\nA. One\nB. Two\nRecommended: B, it's simpler.",
        recommendation!.line,
        true,
      ),
    ).toBe("Which?");
  });

  it.each([
    ["an article", "I recommend a staged rollout (B)."],
    ["a count", "Recommend 2 reviewers for this."],
  ])("doesn't read %s as the recommended option", (_name, line) => {
    const question = `Which?\nA. One\nB. Two\n1. Three\n2. Four\n${line}`;
    expect(askRecommendation(question, decisionOptions(question))?.label ?? null).toBeNull();
  });

  it("keeps the whole question when it offers no buttons", () => {
    expect(questionStem("Plan?\n1. Build\n2. Test", null, true)).toBe("Plan?\n1. Build\n2. Test");
    // Someone who can't answer keeps the choices in the question.
    expect(questionStem("Which?\nA. One\nB. Two", null, false)).toBe("Which?\nA. One\nB. Two");
  });

  it("posts a choice as a Decision comment", () => {
    expect(decisionComment({ label: "B. Two", detail: "", text: "B. Two" })).toBe(
      "Decision: B. Two",
    );
  });
});

describe("whom an ask waits on", () => {
  const ask = {
    reason: "question",
    question: "Which?",
    responders: ["ann.lee@example.com", "bo@example.com"],
    raised_by_user_id: null,
  };

  it.each([
    ["a responder", "bo@example.com", "Waiting on you"],
    ["anyone else", "cy@example.com", "Waiting on Ann Lee and 1 other"],
    ["a signed-out viewer", null, "Waiting on Ann Lee and 1 other"],
  ])("tells %s", (_who, viewer, text) => {
    expect(waitingOnText(askAudience(ask, viewer))).toBe(text);
  });

  it("never waits on the person who raised it", () => {
    const raised = {
      ...ask,
      responders: ["ann.lee@example.com"],
      raised_by_user_id: "ann.lee@example.com",
    };
    expect(askAudience(raised, "ann.lee@example.com")).toEqual({ kind: "none" });
    expect(waitingOnText(askAudience(raised, null))).toBe("Waiting on a person");
  });
});
