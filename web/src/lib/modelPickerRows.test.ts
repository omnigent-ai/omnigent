import { describe, expect, it } from "vitest";
import { modelPickerRows, resetArgumentHint } from "./modelPickerRows";

const makeRows = (overrides: Partial<Parameters<typeof modelPickerRows>[0]> = {}) =>
  modelPickerRows({
    options: [{ id: "one", displayName: "One" }],
    selected: null,
    summary: null,
    supportsModelReset: true,
    routingOn: false,
    disabled: false,
    ...overrides,
  });

describe("model picker row projection", () => {
  it("offers and checks Default only for an unconfigured resettable catalog without its own default", () => {
    expect(makeRows().map(({ kind, checked, value }) => [kind, checked, value])).toEqual([
      ["default", true, null],
      ["catalog", false, "one"],
    ]);
    expect(makeRows({ inferenceConfigured: true }).map((row) => row.kind)).toEqual(["catalog"]);
    expect(makeRows({ supportsModelReset: false }).map((row) => row.kind)).toEqual(["catalog"]);
    expect(
      makeRows({ options: [{ id: "primary", isDefault: true }] }).map(
        ({ kind, value, checked }) => [kind, value, checked],
      ),
    ).toEqual([["catalog", null, true]]);
    expect(
      makeRows({ options: [{ id: "primary", isDefault: true }], supportsModelReset: false })[0]
        .value,
    ).toBe("primary");
  });
  it("preserves Fusion's default and both checks when a combo also has a row", () => {
    const options = [
      { id: "fusion", fusion: { default: "fusion-a-sidekick-b", combos: [] } },
      { id: "fusion-a-sidekick-b" },
    ];
    const rows = makeRows({ options, selected: "fusion-a-sidekick-b" });
    expect(rows.map(({ kind, value, checked }) => [kind, value, checked])).toEqual([
      ["default", null, false],
      ["catalog", "fusion-a-sidekick-b", true],
      ["catalog", "fusion-a-sidekick-b", true],
    ]);
    expect(
      makeRows({ options, selected: "fusion-a-sidekick-b", routingOn: true }).every(
        (row) => !row.checked,
      ),
    ).toBe(true);
  });
  it("adds a disabled checked unlisted selection and gives synthetic rows unique keys", () => {
    const rows = makeRows({
      options: [{ id: "default" }, { id: "current" }],
      selected: "retired",
      summary: "Retired",
    });
    expect(rows.at(-1)).toMatchObject({
      kind: "current",
      id: "retired",
      label: "Retired (current)",
      checked: true,
      disabled: true,
    });
    expect(new Set(rows.map((row) => row.key)).size).toBe(rows.length);
    expect(rows.find((row) => row.id === "default")?.value).toBe("default");
    // Duplicate ids get unique keys that never equal a literal model id.
    const dupes = makeRows({
      options: [{ id: "one" }, { id: "one" }, { id: "one#2" }],
      selected: null,
      summary: null,
    });
    const keys = dupes.map((row) => row.key);
    expect(new Set(keys).size).toBe(dupes.length);
    expect(keys.some((key) => ["one", "one#2", "default"].includes(key))).toBe(false);
    // A model keeps its key when the catalog reorders and grows.
    const grown = makeRows({
      options: [{ id: "gemini" }, { id: "one#2" }, { id: "one" }, { id: "one" }],
      selected: null,
      summary: null,
    });
    const keyOf = (picked: typeof dupes, id: string) => picked.find((row) => row.id === id)?.key;
    expect(keyOf(grown, "one#2")).toBe(keyOf(dupes, "one#2"));
    expect(keyOf(grown, "one")).toBe(keyOf(dupes, "one"));
    const duplicates = makeRows({ options: [{ id: "same" }, { id: "same", isDefault: true }] });
    expect(new Set(duplicates.map((row) => row.key)).size).toBe(duplicates.length);
    expect(duplicates.map((row) => row.value)).toEqual([null, null]);
    expect(makeRows({ selected: "retired", routingOn: true }).at(-1)?.checked).toBe(false);
  });
  it("keeps a Fusion-shaped unlisted selection when the catalog has no Fusion row", () => {
    const rows = makeRows({ options: [{ id: "one" }], selected: "fusion-a-b", summary: null });
    expect(rows.at(-1)).toMatchObject({
      kind: "current",
      id: "fusion-a-b",
      label: "fusion-a-b (current)",
    });
  });
  it("propagates disabled status and detail without changing catalog application ids", () => {
    const rows = makeRows({
      options: [{ id: "off", displayName: "Fast", model: "provider/model" }],
      disabled: true,
    });
    expect(rows.every((row) => row.disabled)).toBe(true);
    expect(rows[1]).toMatchObject({
      id: "off",
      value: "off",
      label: "Fast",
      detail: "provider/model",
    });
  });
});

describe("reset keyword hints", () => {
  it("describes the reset a filter keyword runs instead of using it as typed", () => {
    expect(resetArgumentHint("Default", true)).toBe("↵ resets the model to its default");
    expect(resetArgumentHint("off", false)).toBe(
      "↵ This session does not support resetting the model. Choose a model with /model <name>.",
    );
    expect(resetArgumentHint("gpt-5", true)).toBeNull();
    expect(resetArgumentHint("", true)).toBeNull();
  });
});
