import { describe, expect, it } from "vitest";
import { DEFAULT_MODEL_CHOICE, modelArgumentChoices } from "./modelArgumentChoices";

const OPTIONS = [
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", model: "claude-sonnet-4-6", displayName: "Sonnet 4.6" },
  { id: "gpt" },
];

describe("modelArgumentChoices", () => {
  it("lists each model by its name, with the provider id when it differs", () => {
    const rows = modelArgumentChoices(OPTIONS, {
      current: "claude-sonnet-4-6",
      overridden: true,
      offersDefault: false,
    });
    expect(rows).toEqual([
      { value: "opus", label: "Opus", current: false },
      { value: "sonnet", label: "Sonnet 4.6", detail: "claude-sonnet-4-6", current: true },
      { value: "gpt", label: "gpt", current: false },
    ]);
  });

  it("offers Default when the session can go back to the agent's model, current without an override", () => {
    const rows = modelArgumentChoices(OPTIONS, {
      current: "opus",
      overridden: false,
      offersDefault: true,
    });
    expect(rows.at(-1)).toEqual({
      value: DEFAULT_MODEL_CHOICE,
      label: "Default",
      detail: "The agent's own model",
      current: true,
    });
  });
});
