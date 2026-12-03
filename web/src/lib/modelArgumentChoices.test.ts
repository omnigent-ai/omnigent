import { describe, expect, it } from "vitest";
import { modelArgumentChoices } from "./modelArgumentChoices";

const OPTIONS = [
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", model: "claude-sonnet-4-6", displayName: "Sonnet 4.6" },
  { id: "gpt" },
];
const defaultRow = {
  value: "__default__",
  applyValue: "default",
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

  it("keeps the synthetic Default distinct from colliding catalog and current ids", () => {
    const options = [
      { id: "default", displayName: "Catalog default" },
      { id: "__default__", displayName: "Other" },
    ];
    const rows = modelArgumentChoices(options, { current: "default", supportsModelReset: true });
    expect(rows.map((row) => row.value)).toEqual(["__default___", "default", "__default__"]);
    expect(rows[0]).toMatchObject({ label: "Default", applyValue: "default", current: false });
    expect(rows.filter((row) => row.current).map((row) => row.value)).toEqual(["default"]);
    expect(new Set(rows.map((row) => row.value)).size).toBe(rows.length);

    const unlisted = modelArgumentChoices([], { current: "__default__", supportsModelReset: true });
    expect(unlisted.map((row) => row.value)).toEqual(["__default___", "__default__"]);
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
      [{ value: "primary", applyValue: "default", label: "Primary", current: true }],
    );
    expect(
      modelArgumentChoices(catalog, { current: "primary", supportsModelReset: false }),
    ).toEqual([{ value: "primary", label: "Primary", current: true }]);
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

  it("suppresses all current marks while Smart Routing is on", () => {
    expect(
      modelArgumentChoices(OPTIONS, {
        current: "sonnet",
        supportsModelReset: true,
        routingOn: true,
      }),
    ).toEqual([defaultRow, ...modelRows]);
    expect(
      modelArgumentChoices(OPTIONS, { current: null, supportsModelReset: true, routingOn: true }),
    ).toEqual([defaultRow, ...modelRows]);
    const rows = modelArgumentChoices(OPTIONS, {
      current: "retired",
      supportsModelReset: true,
      routingOn: true,
    });
    expect(rows.at(-1)).toEqual({
      value: "retired",
      label: "retired (current)",
      current: false,
      disabled: true,
    });
  });

  it("checks the Fusion row for a selected Fusion combination", () => {
    const options = [
      { id: "solo", displayName: "Solo" },
      {
        id: "fusion",
        displayName: "Fusion",
        isDefault: true,
        fusion: { default: "fusion-pair", combos: [] },
      },
    ];
    expect(
      modelArgumentChoices(options, { current: "fusion-pair", supportsModelReset: true }),
    ).toEqual([
      { value: "solo", label: "Solo", current: false },
      { value: "fusion", applyValue: "fusion-pair", label: "Fusion", current: true },
    ]);
  });
});
