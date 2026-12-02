import { describe, expect, it } from "vitest";
import { modelArgumentChoices } from "./modelArgumentChoices";

const OPTIONS = [
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", model: "claude-sonnet-4-6", displayName: "Sonnet 4.6" },
  { id: "gpt" },
];
const defaultRow = {
  value: "default",
  label: "Default",
  detail: "The agent's own model",
  current: false,
};
const modelRows = [
  { value: "opus", label: "Opus", current: false },
  { value: "sonnet", label: "Sonnet 4.6", detail: "claude-sonnet-4-6", current: false },
  { value: "gpt", label: "gpt", current: false },
];

describe("modelArgumentChoices", () => {
  it("checks the selected catalog row and not Default", () => {
    expect(modelArgumentChoices(OPTIONS, { current: "sonnet", supportsModelReset: true })).toEqual([
      defaultRow,
      modelRows[0],
      { ...modelRows[1], current: true },
      modelRows[2],
    ]);
  });

  it("checks only Default when no override is selected", () => {
    expect(modelArgumentChoices(OPTIONS, { current: null, supportsModelReset: true })).toEqual([
      { ...defaultRow, current: true },
      ...modelRows,
    ]);
  });

  it("keeps an unlisted current model checked and disabled", () => {
    expect(modelArgumentChoices(OPTIONS, { current: "retired", supportsModelReset: true })).toEqual(
      [
        defaultRow,
        ...modelRows,
        { value: "retired", label: "retired (current)", current: true, disabled: true },
      ],
    );
  });

  it("does not add Default when the catalog provides it or inference is configured", () => {
    const catalog = [{ id: "primary", displayName: "Primary", isDefault: true }];
    expect(modelArgumentChoices(catalog, { current: "primary", supportsModelReset: true })).toEqual(
      [{ value: "primary", label: "Primary", current: true }],
    );
    expect(
      modelArgumentChoices(OPTIONS, {
        current: null,
        supportsModelReset: true,
        inferenceConfigured: true,
      }),
    ).toEqual(modelRows);
    expect(modelArgumentChoices(OPTIONS, { current: null, supportsModelReset: false })).toEqual(
      modelRows,
    );
  });

  it("checks the Fusion row for a selected Fusion combination", () => {
    const options = [
      { id: "solo", displayName: "Solo" },
      { id: "fusion", displayName: "Fusion", fusion: { default: "fusion-pair", combos: [] } },
    ];
    expect(
      modelArgumentChoices(options, { current: "fusion-pair", supportsModelReset: false }),
    ).toEqual([
      { value: "solo", label: "Solo", current: false },
      { value: "fusion", label: "Fusion", current: true },
    ]);
  });
});
