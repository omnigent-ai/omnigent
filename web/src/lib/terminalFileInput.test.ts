import { describe, expect, it } from "vitest";

import {
  terminalFileItemsLabel,
  terminalFilesNotice,
  terminalFilesRefusedNotice,
  terminalFilesSendingNotice,
  terminalPastedFiles,
} from "./terminalFileInput";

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
    expect(terminalFilesNotice([file("shot.png")], "unsupported")).toEqual({
      title: "Files can't be added to a terminal yet",
      description: "shot.png wasn't added. Attach it in the chat instead.",
    });
  });

  it("speaks of several files in the plural", () => {
    expect(terminalFilesNotice([file("a.png"), file("b.txt")], "unsupported")).toEqual({
      title: "Files can't be added to a terminal yet",
      description: "a.png and b.txt weren't added. Attach them in the chat instead.",
    });
  });

  // A pasted screenshot often has no name; it reads as the composer names it.
  it("names an unnamed pasted image as the composer does", () => {
    expect(terminalFilesNotice([file("")], "unsupported").description).toBe(
      "image.png wasn't added. Attach it in the chat instead.",
    );
  });

  it.each([
    [
      "unsafe-name",
      "This name can't be typed safely",
      "shot.png wasn't added because a name has characters a terminal can't take, such as control or invisible characters. Rename it, or attach it in the chat instead.",
    ],
    [
      "abandoned",
      "The drop stopped",
      "shot.png wasn't added because the terminal changed while it was being added. Drop it again.",
    ],
    ["failed", "Couldn't add the dropped items", "shot.png wasn't added. Try dropping it again."],
  ] as const)("says why a drop ended: %s", (reason, title, description) => {
    expect(terminalFilesNotice([file("shot.png")], reason)).toEqual({ title, description });
  });

  it("speaks of a stopped drop of several items in the plural", () => {
    expect(terminalFilesNotice([file("a.png"), file("b")], "abandoned").description).toBe(
      "a.png and b weren't added because the terminal changed while they were being added. Drop them again.",
    );
  });

  it("tells a viewer the terminal is view-only", () => {
    expect(terminalFilesNotice([file("shot.png")], "read-only")).toEqual({
      title: "This terminal is view-only",
      description: "You can't type in it, so shot.png wasn't added.",
    });
  });
});

/** A clipboard holding `files` and `text`, shaped like the DataTransfer a paste event carries. */
function clipboard(files: File[], text: string): DataTransfer {
  return {
    items: files.map((item) => ({ kind: "file", getAsFile: () => item })),
    getData: (type: string) => (type === "text/plain" ? text : ""),
  } as unknown as DataTransfer;
}

describe("terminalPastedFiles", () => {
  const shot = file("shot one.png");
  const notes = file("notes.txt");
  const leading = file(" notes.txt");
  const trailing = file("notes.txt ");
  const twoLines = file("a\nb.txt");

  it.each([
    ["no text", [shot], ""],
    ["only whitespace", [shot], " \n"],
    ["the file's name", [shot], "shot one.png"],
    ["each file's name on its own line", [shot, notes], "shot one.png\r\nnotes.txt\n"],
    ["an absolute path", [shot], "/home/example/Pictures/shot one.png"],
    ["a file URL", [shot], "file:///home/example/Pictures/shot%20one.png"],
    ["a file URL in capitals", [shot], "FILE:///home/example/Pictures/shot%20one.png"],
    ["a name with a leading space, as written", [leading], " notes.txt"],
    ["a name with a trailing space, as written", [trailing], "notes.txt "],
    ["a name holding a newline, as written", [twoLines], "a\nb.txt"],
    ["a name holding a newline, with a line ending", [twoLines], "a\nb.txt\r\n"],
    ["names with spaces and newlines, one per line", [leading, twoLines], " notes.txt\na\nb.txt"],
    ["a path to a name with a trailing space", [trailing], "/home/example/notes.txt "],
    ["an absolute path to a name holding a newline", [twoLines], "/tmp/a\nb.txt"],
    ["a file URL to a name holding a newline", [twoLines], "file:///tmp/a%0Ab.txt"],
    [
      "paths to two names, one holding a newline",
      [twoLines, notes],
      "/tmp/a\nb.txt\n/tmp/notes.txt",
    ],
    ["names separated by blank lines", [shot, notes], "\nshot one.png\n\r\nnotes.txt\n"],
    ["a Windows drive path", [shot], "C:\\Users\\example\\shot one.png"],
    ["a Windows share path", [shot], "\\\\server\\share\\shot one.png"],
  ])("claims files whose text is %s", (_case, files, text) => {
    expect(terminalPastedFiles(clipboard(files, text))).toEqual(files);
  });

  // Spreadsheets and rich-text apps put real text beside an image; that text is the paste.
  it.each([
    ["spreadsheet cells", [shot], "cell one\tcell two"],
    ["a sentence", [shot], "see the attached chart"],
    ["a command naming the file", [shot], "cat ~/shot one.png"],
    ["a relative path", [shot], "Pictures/shot one.png"],
    ["another file's path", [shot], "/home/example/other.png"],
    ["a name plus other text", [shot], "shot one.png\nmore text"],
    ["a broken file URL", [shot], "file://%E0%A4%A"],
    ["a name with spaces plus other text", [leading], " notes.txt is attached"],
    ["half of a name that holds a newline", [twoLines], "a"],
    ["a path to half of a name that holds a newline", [twoLines], "/tmp/a\nb.txt.bak"],
    ["a path to a name holding a newline, then other text", [twoLines], "/tmp/a\nb.txt\nrm x"],
    ["a drive-relative Windows path", [shot], "C:shot one.png"],
  ])("leaves %s to the terminal", (_case, files, text) => {
    expect(terminalPastedFiles(clipboard(files, text))).toEqual([]);
  });

  it("has nothing to claim in a text-only paste", () => {
    expect(terminalPastedFiles(clipboard([], "echo hi"))).toEqual([]);
    expect(terminalPastedFiles(null)).toEqual([]);
  });
});

describe("terminalPastedFiles on long text", () => {
  // A long paste is real content: it is never checked line by line against the names.
  it("leaves text longer than a file copy to the terminal", () => {
    const long = Array.from({ length: 20_000 }, () => "notes.txt").join("\n");
    expect(terminalPastedFiles(clipboard([file("notes.txt")], long))).toEqual([]);
  });

  // Thousands of short lines under the size cap: answered without running out of stack.
  it("answers a name followed by 20,000 blank lines and other text", () => {
    const text = `notes.txt${"\n".repeat(20_000)}x`;
    expect(() => terminalPastedFiles(clipboard([file("notes.txt")], text))).not.toThrow();
    expect(terminalPastedFiles(clipboard([file("notes.txt")], text))).toEqual([]);
    const blankTail = `notes.txt${"\n".repeat(20_000)}`;
    expect(terminalPastedFiles(clipboard([file("notes.txt")], blankTail))).toHaveLength(1);
  });

  it("claims a copy of many files quickly", () => {
    const files = Array.from({ length: 500 }, (_, index) => file(`f${index}.png`));
    const text = files.map((item) => `/tmp/${item.name}`).join("\n");
    expect(terminalPastedFiles(clipboard(files, text))).toEqual(files);
  });
});

describe("notices for files sent to another computer", () => {
  const files = [new File(["a"], "a.png"), new File(["b"], "b.png")];

  it.each([
    ["folder", "Folders can only be added to terminals on this computer"],
    ["too-many", "Add up to 10 files at a time"],
    ["cancelled-after-send", "Cancelled"],
  ] as const)("words %s", (reason, title) => {
    expect(terminalFilesNotice(files, reason).title).toBe(title);
  });

  it("carries the server's reason", () => {
    expect(terminalFilesRefusedNotice(files.slice(0, 1), "Not in this sandbox.")).toEqual({
      title: "Couldn't add to the terminal",
      description: "a.png wasn't added. Not in this sandbox.",
    });
  });

  it("shows which file is going, and how much of the drop has gone", () => {
    expect(terminalFilesSendingNotice(files, { index: 1, count: 2, sent: 3, total: 4 })).toEqual({
      title: "Adding 2 of 2",
      description: "Sending b.png to the terminal's computer… 75%",
    });
    expect(
      terminalFilesSendingNotice(files.slice(0, 1), { index: 0, count: 1, sent: 0, total: 0 })
        .title,
    ).toBe("Adding file");
  });
});
