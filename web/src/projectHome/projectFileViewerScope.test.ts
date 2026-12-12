import { describe, expect, it } from "vitest";
import { isViewerLinkActivation } from "./projectFileViewerScope";

const plain = {
  defaultPrevented: false,
  button: 0,
  metaKey: false,
  ctrlKey: false,
  altKey: false,
  shiftKey: false,
};

function anchor(markup: string): Element {
  const host = document.createElement("div");
  host.innerHTML = markup;
  return host.querySelector("a")!;
}

describe("isViewerLinkActivation", () => {
  it.each([
    ["a plain primary click", plain, '<a href="/v1/projects/p/files/f/content">x</a>', true],
    ["a prevented click", { ...plain, defaultPrevented: true }, '<a href="/f">x</a>', false],
    ["a middle click", { ...plain, button: 1 }, '<a href="/f">x</a>', false],
    ["Shift", { ...plain, shiftKey: true }, '<a href="/f">x</a>', false],
    ["Alt", { ...plain, altKey: true }, '<a href="/f">x</a>', false],
    ["Ctrl", { ...plain, ctrlKey: true }, '<a href="/f">x</a>', false],
    ["Meta", { ...plain, metaKey: true }, '<a href="/f">x</a>', false],
    ["a download attribute", plain, '<a href="/f" download>x</a>', false],
    ["a download query", plain, '<a href="/f/content?download=1">x</a>', false],
    ["an editable link", plain, '<p contenteditable="true"><a href="/f">x</a></p>', false],
    ["an unparseable href", plain, '<a href="http://[">x</a>', false],
  ])("%s", (_name, event, markup, expected) => {
    expect(isViewerLinkActivation(event, anchor(markup))).toBe(expected);
  });
});
