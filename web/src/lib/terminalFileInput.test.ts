import { describe, expect, it } from "vitest";

import { terminalFileItemsLabel, terminalFilesNotice } from "./terminalFileInput";

function file(name: string): File {
  return new File(["x"], name, { type: "image/png" });
}

describe("terminalFileItemsLabel", () => {
  it.each([
    [["a.png"], "a.png"],
    [["a.png", "b.png"], "a.png and b.png"],
    [["a.png", "b.png", "c.png"], "a.png and 2 more"],
  ])("names %j as %s", (names, expected) => {
    expect(terminalFileItemsLabel(names)).toBe(expected);
  });
});

describe("terminalFilesNotice", () => {
  it("says the file wasn't added and points to the chat", () => {
    expect(terminalFilesNotice([file("shot.png")], { readOnly: false })).toEqual({
      title: "Files can't be added to a terminal yet",
      description: "shot.png wasn't added. Attach it in the chat instead.",
    });
  });

  it("speaks of several files in the plural", () => {
    expect(terminalFilesNotice([file("a.png"), file("b.txt")], { readOnly: false })).toEqual({
      title: "Files can't be added to a terminal yet",
      description: "a.png and b.txt weren't added. Attach them in the chat instead.",
    });
  });

  // A pasted screenshot often has no name; it reads as the composer names it.
  it("names an unnamed pasted image as the composer does", () => {
    expect(terminalFilesNotice([file("")], { readOnly: false }).description).toBe(
      "image.png wasn't added. Attach it in the chat instead.",
    );
  });

  it("tells a viewer the terminal is view-only", () => {
    expect(terminalFilesNotice([file("shot.png")], { readOnly: true })).toEqual({
      title: "This terminal is view-only",
      description: "You can't type in it, so shot.png wasn't added.",
    });
  });
});
