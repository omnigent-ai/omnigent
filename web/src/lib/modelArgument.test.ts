// The rows /model's inline list offers, the tiers a typed token ranks them into, and
// the draft shapes the list opens on.

import { describe, expect, it } from "vitest";
import {
  exactMatchIndex,
  hasCatalogRow,
  modelArgumentRows,
  rankModelArgumentRows,
  slashModelFilter,
  type ModelArgumentRow,
} from "./modelArgument";
import type { NativeModelOption } from "./types";

const option = (id: string, fields: Partial<NativeModelOption> = {}): NativeModelOption => ({
  id,
  ...fields,
});

const values = (rows: readonly ModelArgumentRow[]) => rows.map((row) => row.value);

describe("slashModelFilter", () => {
  it("reads the single token after /model with the caret at its end", () => {
    expect(slashModelFilter("/model ", 7)).toBe("");
    expect(slashModelFilter("/model op", 9)).toBe("op");
    expect(slashModelFilter("/MODEL Op", 9)).toBe("Op");
  });

  it("stays closed for other drafts", () => {
    expect(slashModelFilter("/model", 6)).toBeNull();
    expect(slashModelFilter("/model  ", 8)).toBeNull();
    expect(slashModelFilter("/model two words", 16)).toBeNull();
    expect(slashModelFilter("/models x", 9)).toBeNull();
    expect(slashModelFilter("/effort high", 12)).toBeNull();
  });

  it("leaves command and skill tokens to command completion", () => {
    expect(slashModelFilter("/model /", 8)).toBeNull();
    expect(slashModelFilter("/model /mcp", 11)).toBeNull();
    expect(slashModelFilter("/model $review", 14)).toBeNull();
  });

  it("stays closed when the caret is not collapsed at the end", () => {
    expect(slashModelFilter("/model op", 7)).toBeNull();
    expect(slashModelFilter("/model opus", 6)).toBeNull();
  });
});

describe("modelArgumentRows", () => {
  it("labels rows with the display name and the id as detail when it differs", () => {
    const rows = modelArgumentRows([option("sonnet", { displayName: "Sonnet 4.6" })], {
      current: null,
      offersDefault: false,
    });
    expect(rows).toEqual([
      { value: "sonnet", label: "Sonnet 4.6", detail: "sonnet", checked: false },
    ]);
  });

  it("drops the id detail when the label already is the id", () => {
    const rows = modelArgumentRows([option("opus", { displayName: "opus" })], {
      current: null,
      offersDefault: false,
    });
    expect(rows[0]?.detail).toBeUndefined();
  });

  it("excludes ids the handler would misapply: null, empty, whitespace, reset keywords, Fusion", () => {
    const rows = modelArgumentRows(
      [
        // A vendor catalog can send a null id on the wire.
        { ...option("broken", { displayName: "Broken row" }), id: null as unknown as string },
        option(""),
        option("two words"),
        option("default"),
        option("OFF"),
        option("reset"),
        option("fusion", { fusion: { combos: [], default: "fusion-x" } }),
        option("opus"),
      ],
      { current: null, offersDefault: false },
    );
    expect(values(rows)).toEqual(["opus"]);
  });

  it("offers the Default row only with reset support, labelled as the reset", () => {
    const options = [option("opus")];
    expect(values(modelArgumentRows(options, { current: "opus", offersDefault: true }))).toEqual([
      "opus",
      "default",
    ]);
    expect(values(modelArgumentRows(options, { current: "opus", offersDefault: false }))).toEqual([
      "opus",
    ]);
    expect(modelArgumentRows([], { current: null, offersDefault: true })).toEqual([
      { value: "default", label: "Default", detail: "Resets to the agent's model", checked: true },
    ]);
  });

  it("checks the current model, and Default when the session is on it", () => {
    const rows = modelArgumentRows([option("opus"), option("sonnet")], {
      current: "sonnet",
      offersDefault: true,
    });
    expect(rows.map((row) => row.checked)).toEqual([false, true, false]);
    expect(modelArgumentRows([], { current: null, offersDefault: true })[0]?.checked).toBe(true);
    expect(modelArgumentRows([], { current: "sonnet", offersDefault: true })[0]?.checked).toBe(
      false,
    );
  });

  it("keeps the first row per id when the catalog repeats one", () => {
    const rows = modelArgumentRows(
      [option("opus", { displayName: "First" }), option("opus", { displayName: "Second" })],
      { current: "opus", offersDefault: false },
    );
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ value: "opus", label: "First", checked: true });
  });

  it("checks nothing while Smart Routing is on", () => {
    const rows = modelArgumentRows([option("opus"), option("sonnet")], {
      current: "sonnet",
      offersDefault: true,
      routingOn: true,
    });
    expect(rows.every((row) => !row.checked)).toBe(true);
  });
});

describe("hasCatalogRow", () => {
  it("reads true with a catalog row and false with only the Default row", () => {
    expect(hasCatalogRow(modelArgumentRows([], { current: null, offersDefault: true }))).toBe(
      false,
    );
    expect(hasCatalogRow(modelArgumentRows([], { current: null, offersDefault: false }))).toBe(
      false,
    );
    expect(
      hasCatalogRow(modelArgumentRows([option("opus")], { current: null, offersDefault: true })),
    ).toBe(true);
  });
});

describe("rankModelArgumentRows", () => {
  const rows = modelArgumentRows(
    [
      option("haiku", { displayName: "Fast" }),
      option("claude-opus-4-8", { displayName: "Opus" }),
      option("opus"),
      option("sonnet", { displayName: "Sonnet" }),
    ],
    { current: null, offersDefault: false },
  );

  it("keeps catalog order when nothing is typed", () => {
    expect(values(rankModelArgumentRows(rows, ""))).toEqual([
      "haiku",
      "claude-opus-4-8",
      "opus",
      "sonnet",
    ]);
  });

  it("ranks an id prefix ahead of a substring and stays stable within a tier", () => {
    expect(values(rankModelArgumentRows(rows, "s"))).toEqual([
      "sonnet",
      "haiku",
      "claude-opus-4-8",
      "opus",
    ]);
    expect(values(rankModelArgumentRows(rows, "so"))).toEqual(["sonnet"]);
  });

  it("ranks all five tiers: exact id, exact label, id prefix, label prefix, substring", () => {
    const competing = modelArgumentRows(
      [
        option("copilot", { displayName: "Stop" }),
        option("zed", { displayName: "Opal" }),
        option("x-op", { displayName: "OP" }),
        option("opal", { displayName: "Zed" }),
        option("op"),
      ],
      { current: null, offersDefault: false },
    );
    expect(values(rankModelArgumentRows(competing, "op"))).toEqual([
      "op",
      "x-op",
      "opal",
      "zed",
      "copilot",
    ]);
  });

  it("matches case-insensitively", () => {
    expect(values(rankModelArgumentRows(rows, "OPUS"))).toEqual(["opus", "claude-opus-4-8"]);
    expect(values(rankModelArgumentRows(rows, "fast"))).toEqual(["haiku"]);
  });
});

describe("exactMatchIndex", () => {
  const rows = modelArgumentRows([option("opus"), option("sonnet-4", { displayName: "Sonnet" })], {
    current: null,
    offersDefault: false,
  });

  it("finds an exact id or label, else none", () => {
    expect(exactMatchIndex(rows, "opus")).toBe(0);
    // The label differs from the id, so only label matching finds this row.
    expect(exactMatchIndex(rows, "sonnet")).toBe(1);
    expect(exactMatchIndex(rows, "so")).toBe(-1);
    expect(exactMatchIndex(rows, "opus-long")).toBe(-1);
  });

  it("never highlights with nothing typed", () => {
    expect(exactMatchIndex(rows, "")).toBe(-1);
  });
});
