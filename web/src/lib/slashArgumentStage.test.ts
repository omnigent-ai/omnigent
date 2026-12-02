import { describe, expect, it } from "vitest";
import {
  rankChoices,
  slashArgumentStage,
  type SlashArgumentChoices,
  type SlashArgumentOption,
} from "./slashArgumentStage";

const MODELS: SlashArgumentOption[] = [
  { value: "opus", label: "Opus 4.8", current: true },
  { value: "sonnet", label: "Sonnet 4.6" },
  { value: "gateway-gpt-plus", label: "GPT-5.4" },
];
const ready = (options: SlashArgumentOption[]): SlashArgumentChoices => ({
  options,
  status: "ready",
});
const choices = { "/model": ready(MODELS) };

describe("slashArgumentStage", () => {
  it("opens once a command that takes a choice is followed by a space", () => {
    expect(slashArgumentStage("/model", 6, choices)).toBeNull();
    expect(slashArgumentStage("/model ", 7, choices)).toEqual({
      command: "/model",
      filter: "",
      options: MODELS,
      status: "ready",
      empty: false,
    });
  });

  it("filters by what follows, names that start with it first", () => {
    // "Sonnet" starts with "s"; "Opus" and "gateway-gpt" only contain it.
    const stage = slashArgumentStage("/model s", 8, choices);
    expect(stage?.options.map((option) => option.value)).toEqual([
      "sonnet",
      "opus",
      "gateway-gpt-plus",
    ]);
  });

  it("matches the command whatever its case", () => {
    expect(slashArgumentStage("/Model gpt", 10, choices)?.command).toBe("/model");
  });

  it.each([
    ["an unknown command", "/compact ", 9],
    ["a second word", "/model a b", 10],
    ["a caret before the end", "/model so", 7],
    ["text before the command", "please /model ", 14],
    ["a slash command as the argument", "/model /review", 14],
    ["a skill token as the argument", "/model $deploy", 14],
  ])("stays closed for %s", (_name, text, caret) => {
    expect(slashArgumentStage(text, caret, choices)).toBeNull();
  });

  it("tells a command with no choices apart from a filter that matches none", () => {
    expect(slashArgumentStage("/model x", 8, { "/model": ready([]) })).toMatchObject({
      empty: true,
    });
    expect(slashArgumentStage("/model zzz", 10, choices)).toMatchObject({
      empty: false,
      options: [],
    });
  });

  it("carries the choices' loading or error status and retry", () => {
    const retry = () => {};
    expect(
      slashArgumentStage("/model ", 7, { "/model": { options: [], status: "error", retry } }),
    ).toMatchObject({ status: "error", retry, empty: true });
  });
});

describe("rankChoices", () => {
  it("keeps every choice, in order, for an empty filter", () => {
    expect(rankChoices(MODELS, "")).toEqual(MODELS);
  });

  it("matches a choice's value as well as its label", () => {
    expect(rankChoices(MODELS, "gateway").map((option) => option.label)).toEqual(["GPT-5.4"]);
  });

  it("puts an exact id ahead of a longer one it begins", () => {
    const rows = [
      { value: "opus-long", label: "Opus Long" },
      { value: "opus", label: "Opus" },
    ];
    expect(rankChoices(rows, "opus").map((option) => option.value)).toEqual(["opus", "opus-long"]);
    expect(rankChoices(rows, "OPUS")[0].value).toBe("opus");
  });
});
