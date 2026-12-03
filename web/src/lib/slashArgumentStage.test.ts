import { expect, it } from "vitest";
import { modelPickerRows } from "./modelPickerRows";
import { rankModelRows, slashArgumentStage } from "./slashArgumentStage";

const rows = modelPickerRows({
  options: [
    { id: "contains-foo", displayName: "Other foo" },
    { id: "fooz", displayName: "Other" },
    { id: "else", displayName: "Foo label" },
    { id: "foo", displayName: "Other exact" },
    { id: "last", displayName: "Foo" },
    { id: "foo2", displayName: "Again" },
  ],
  selected: null,
  summary: null,
  supportsModelReset: false,
  routingOn: false,
  disabled: false,
});

it("ranks id exact, label exact, id prefix, label prefix and substring stably, case-insensitively", () => {
  expect(rankModelRows(rows, "FOO").map((row) => row.id)).toEqual([
    "foo",
    "last",
    "fooz",
    "foo2",
    "else",
    "contains-foo",
  ]);
  expect(rankModelRows(rows, "provider")).toEqual([]);
});
it("parses only a complete model argument at a collapsed caret at the end", () => {
  expect(slashArgumentStage("/MODEL foo", 10, rows, "ready")?.filter).toBe("foo");
  for (const text of ["/model", "/model foo\nbar", "x /model foo"])
    expect(slashArgumentStage(text, text.length, rows, "ready")).toBeNull();
  const label = "/model  Foo label";
  expect(slashArgumentStage(label, label.length, rows, "ready")?.options[0].id).toBe("else");
  expect(slashArgumentStage("/model /foo", 11, rows, "ready")?.filter).toBe("/foo");
  expect(slashArgumentStage("/model foo", 7, rows, "ready")).toBeNull();
});
