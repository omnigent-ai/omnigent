// Clipboard helpers preserve rich link payloads and plain-text fallbacks.
import { afterEach, describe, expect, it, vi } from "vitest";

import { copyLink, copyRichText, copyText, readClipboardText } from "./clipboard";

const clipboardDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, "clipboard");
const execCommandDescriptor = Object.getOwnPropertyDescriptor(Document.prototype, "execCommand");

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
  document.getSelection()?.removeAllRanges();

  if (clipboardDescriptor) {
    Object.defineProperty(Navigator.prototype, "clipboard", clipboardDescriptor);
  } else {
    delete (Navigator.prototype as { clipboard?: unknown }).clipboard;
  }

  if (execCommandDescriptor) {
    Object.defineProperty(Document.prototype, "execCommand", execCommandDescriptor);
  } else {
    delete (Document.prototype as { execCommand?: unknown }).execCommand;
  }
});

describe("copyText", () => {
  it("selects an off-screen textarea and writes exact text through the fallback copy event", async () => {
    const setData = vi.fn();
    const selectedTextAreas: HTMLTextAreaElement[] = [];
    const originalSelect = HTMLTextAreaElement.prototype.select;
    const originalFocus = HTMLTextAreaElement.prototype.focus;
    const selectedRange = document.createRange();
    const existingText = document.createTextNode("existing selection");
    const selectionContainer = document.createElement("p");
    const focusTarget = document.createElement("button");

    focusTarget.textContent = "keep focus";
    document.body.appendChild(focusTarget);
    focusTarget.focus();
    selectionContainer.appendChild(existingText);
    document.body.appendChild(selectionContainer);
    selectedRange.selectNodeContents(existingText);
    document.getSelection()?.removeAllRanges();
    document.getSelection()?.addRange(selectedRange);

    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: undefined,
    });
    vi.spyOn(HTMLTextAreaElement.prototype, "focus").mockImplementation(function focus(
      this: HTMLTextAreaElement,
    ) {
      originalFocus.call(this);
    });
    vi.spyOn(HTMLTextAreaElement.prototype, "select").mockImplementation(function select(
      this: HTMLTextAreaElement,
    ) {
      selectedTextAreas.push(this);
      originalSelect.call(this);
    });
    Object.defineProperty(Document.prototype, "execCommand", {
      configurable: true,
      value: vi.fn((command: string) => {
        expect(command).toBe("copy");
        expect(selectedTextAreas).toHaveLength(1);
        expect(selectedTextAreas[0]?.value).toBe("first line\nsecond line");
        expect(selectedTextAreas[0]?.selectionStart).toBe(0);
        expect(selectedTextAreas[0]?.selectionEnd).toBe("first line\nsecond line".length);
        expect(document.body.contains(selectedTextAreas[0] ?? null)).toBe(true);

        const event = new Event("copy", {
          bubbles: true,
          cancelable: true,
        }) as ClipboardEvent;
        Object.defineProperty(event, "clipboardData", {
          configurable: true,
          value: { setData },
        });
        document.dispatchEvent(event);
        return true;
      }),
    });

    await expect(copyText("first line\nsecond line")).resolves.toBeUndefined();

    expect(setData).toHaveBeenCalledTimes(1);
    expect(setData).toHaveBeenCalledWith("text/plain", "first line\nsecond line");
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.getSelection()?.rangeCount).toBe(1);
    expect(document.getSelection()?.toString()).toBe("existing selection");
    expect(document.activeElement).toBe(focusTarget);
  });

  it("falls back to selected-textarea copy when async clipboard rejects", async () => {
    const writeText = vi.fn().mockRejectedValue(new Error("permission denied"));
    const selectedTextAreas: HTMLTextAreaElement[] = [];

    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    vi.spyOn(HTMLTextAreaElement.prototype, "select").mockImplementation(function select(
      this: HTMLTextAreaElement,
    ) {
      selectedTextAreas.push(this);
    });
    Object.defineProperty(Document.prototype, "execCommand", {
      configurable: true,
      value: vi.fn((command: string) => {
        expect(command).toBe("copy");
        expect(selectedTextAreas[0]?.value).toBe("fallback text");
        return true;
      }),
    });

    await expect(copyText("fallback text")).resolves.toBeUndefined();

    expect(writeText).toHaveBeenCalledWith("fallback text");
    expect(document.execCommand).toHaveBeenCalledWith("copy");
  });
});

describe("copyRichText", () => {
  it("carries both flavors through the fallback copy event", async () => {
    const setData = vi.fn();

    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: undefined,
    });
    vi.spyOn(HTMLTextAreaElement.prototype, "select").mockImplementation(() => {});
    Object.defineProperty(Document.prototype, "execCommand", {
      configurable: true,
      value: vi.fn(() => {
        const event = new Event("copy", { bubbles: true, cancelable: true }) as ClipboardEvent;
        Object.defineProperty(event, "clipboardData", {
          configurable: true,
          value: { setData },
        });
        document.dispatchEvent(event);
        return true;
      }),
    });

    await expect(
      copyRichText({ html: "<p><strong>hi</strong></p>", text: "**hi**" }),
    ).resolves.toBeUndefined();

    expect(setData).toHaveBeenCalledWith("text/plain", "**hi**");
    expect(setData).toHaveBeenCalledWith("text/html", "<p><strong>hi</strong></p>");
  });

  it("degrades to a plain-text write when no path can carry the HTML", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);

    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    Object.defineProperty(Document.prototype, "execCommand", {
      configurable: true,
      value: vi.fn(() => false),
    });

    await expect(copyRichText({ html: "<p>hi</p>", text: "hi" })).resolves.toBeUndefined();

    expect(writeText).toHaveBeenCalledWith("hi");
  });
});

describe("copyLink", () => {
  it("offers an escaped HTML link alongside the exact plain-text label", async () => {
    class FakeClipboardItem {
      items: Record<string, Blob>;
      constructor(items: Record<string, Blob>) {
        this.items = items;
      }
    }
    const write = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      value: { write },
    });

    const label = `T-7 <>&"'`;
    await copyLink(label, 'https://example.com/projects/Example?ticket=abc&projectId="project"');

    expect(write).toHaveBeenCalledTimes(1);
    const [item] = write.mock.calls[0]![0] as FakeClipboardItem[];
    expect(Object.keys(item!.items)).toEqual(["text/html", "text/plain"]);
    expect(item!.items["text/html"]!.type).toBe("text/html");
    expect(item!.items["text/plain"]!.type).toBe("text/plain");
    expect(await item!.items["text/plain"]!.text()).toBe(label);
    expect(await item!.items["text/html"]!.text()).toBe(
      '<a href="https://example.com/projects/Example?ticket=abc&amp;projectId=&quot;project&quot;">T-7 &lt;&gt;&amp;&quot;&#39;</a>',
    );
  });

  it.each(["no ClipboardItem", "no write", "write rejects", "constructor throws"])(
    "falls back to plain-text copying when %s",
    async (failure) => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      const write = vi.fn().mockRejectedValue(new Error("Clipboard denied"));
      vi.stubGlobal(
        "ClipboardItem",
        failure === "no ClipboardItem"
          ? undefined
          : function FakeClipboardItem() {
              if (failure === "constructor throws") throw new Error("Unsupported type");
            },
      );
      Object.defineProperty(Navigator.prototype, "clipboard", {
        configurable: true,
        value: { writeText, ...(failure === "no write" ? {} : { write }) },
      });

      await copyLink("T-7", "https://example.com/projects/Example?ticket=abc");

      expect(writeText).toHaveBeenCalledExactlyOnceWith("T-7");
    },
  );
});

describe("readClipboardText", () => {
  function clipboardReading(readText: () => Promise<string>) {
    Object.defineProperty(Navigator.prototype, "clipboard", {
      configurable: true,
      get: () => ({ readText }),
    });
  }

  it("returns the clipboard's text", async () => {
    clipboardReading(() => Promise.resolve("pasted"));
    await expect(readClipboardText()).resolves.toBe("pasted");
  });

  it("returns null when the page may not read the clipboard", async () => {
    clipboardReading(() => Promise.reject(new DOMException("denied", "NotAllowedError")));
    await expect(readClipboardText()).resolves.toBeNull();
  });
});
