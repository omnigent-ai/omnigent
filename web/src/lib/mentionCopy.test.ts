import { fireEvent } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { copyRichText, copyText } from "@/lib/clipboard";
import {
  matchMentionCopy,
  recordTranscriptMentionCopy,
  rememberMentionCopy,
  transcriptMentionCopy,
  type MentionCopyRecord,
} from "./mentionCopy";

// The markers a sent user message's pills carry, as ChatMarkdown renders them.
const PLANNING = '[Session: "Planning session" id=s_planning subagent=no]';
const README = "[Attached: README.md]";
// An inline pill as Chrome lays it out: an inline-flex box inside the sentence.
const pill = (marker: string, label: string) =>
  `<span data-omnigent-mention="${marker.replace(/"/g, "&quot;")}" style="display: inline-flex">${label}</span>`;

/** A user message's container holding `html`, and a range over all of it. */
function message(html: string) {
  const container = document.createElement("div");
  container.innerHTML = html;
  document.body.append(container);
  const range = document.createRange();
  range.selectNodeContents(container);
  return { container, range };
}

afterEach(() => {
  document.body.replaceChildren();
});

describe("transcriptMentionCopy", () => {
  it("joins the line breaks Chrome puts around inline pills into one clean text", () => {
    const { container, range } = message(
      `Ask ${pill(PLANNING, "@Planning session")} to review ${pill(README, "@README.md")}`,
    );

    const record = transcriptMentionCopy(
      "Ask \n@Planning session\n to review \n@README.md",
      range,
      container,
    );

    expect(record?.copiedText).toBe("Ask \n@Planning session\n to review \n@README.md");
    expect(record?.text).toBe("Ask @Planning session to review @README.md");
    expect(record?.chips).toEqual([
      { start: 4, end: 21, marker: PLANNING },
      { start: 32, end: 42, marker: README },
    ]);
  });

  it.each([
    [
      "an inline element",
      `<em style="display: inline">Read</em>${pill(README, "@README.md")}`,
      "Read\n@README.md",
      "Read@README.md",
      [{ start: 4, end: 14, marker: README }],
    ],
    [
      "a block sibling",
      `<div style="display: block">Intro</div>${pill(README, "@README.md")}`,
      "Intro\n@README.md",
      "Intro\n@README.md",
      [{ start: 6, end: 16, marker: README }],
    ],
    [
      "an inline wrapper around the pill",
      `Ask <strong>${pill(README, "@README.md")}</strong>`,
      "Ask \n@README.md",
      "Ask @README.md",
      [{ start: 4, end: 14, marker: README }],
    ],
    [
      "a <br> and the newline the renderer puts after it, before the pill",
      `Hello<br>\n${pill(README, "@README.md")}`,
      "Hello\n@README.md",
      "Hello\n@README.md",
      [{ start: 6, end: 16, marker: README }],
    ],
    [
      "the newline the renderer puts before a <br>, after the pill",
      `${pill(README, "@README.md")}\n<br>Hello`,
      "@README.md\nHello",
      "@README.md\nHello",
      [{ start: 0, end: 10, marker: README }],
    ],
  ])(
    "keeps or drops the line break beside %s by its layout",
    (_neighbour, markup, browserText, text, chips) => {
      const { container, range } = message(markup);

      const record = transcriptMentionCopy(browserText, range, container);

      expect(record?.text).toBe(text);
      expect(record?.chips).toEqual(chips);
    },
  );

  it("records only the pills a selection covers whole", () => {
    const { container, range } = message(
      `Ask ${pill(PLANNING, "@Planning session")} to review ${pill(README, "@README.md")} now`,
    );
    // Start the selection in the text after the first pill, so only the second is covered.
    const afterFirstPill = container.childNodes[2]!;
    range.setStart(afterFirstPill, 0);

    const record = transcriptMentionCopy(" to review \n@README.md now", range, container);

    expect(record?.text).toBe(" to review @README.md now");
    expect(record?.chips).toEqual([{ start: 11, end: 21, marker: README }]);
  });

  it("records a pill whose whole label the selection covers from inside it", () => {
    const { container } = message(pill(PLANNING, "@Planning session"));
    const label = container.querySelector("span")!.firstChild!;
    const range = document.createRange();
    range.setStart(label, 0);
    range.setEnd(label, label.textContent!.length);

    const whole = transcriptMentionCopy("@Planning session", range, container);
    const partial = transcriptMentionCopy("Planning", range, container);

    expect(whole).toEqual({
      copiedText: "@Planning session",
      text: "@Planning session",
      chips: [{ start: 0, end: 17, marker: PLANNING }],
    });
    expect(partial).toBeNull();
  });

  it("records the last pill when the selection ends inside its text", () => {
    const { container, range } = message(
      `Ask ${pill(PLANNING, "@Planning session")} to review ${pill(README, "@README.md")}`,
    );
    // Chrome ends a drag-selection of the whole sentence inside the final pill's text node.
    const lastLabel = container.querySelectorAll("span")[1]!.firstChild!;
    range.setEnd(lastLabel, lastLabel.textContent!.length);

    const record = transcriptMentionCopy(
      "Ask \n@Planning session\n to review \n@README.md",
      range,
      container,
    );

    expect(record?.text).toBe("Ask @Planning session to review @README.md");
    expect(record?.chips).toEqual([
      { start: 4, end: 21, marker: PLANNING },
      { start: 32, end: 42, marker: README },
    ]);
  });

  it("records the first pill when the selection starts at offset 0 inside its text", () => {
    const { container, range } = message(
      `${pill(PLANNING, "@Planning session")} to review ${pill(README, "@README.md")}`,
    );
    const firstLabel = container.querySelector("span")!.firstChild!;
    range.setStart(firstLabel, 0);

    const record = transcriptMentionCopy(
      "@Planning session\n to review \n@README.md",
      range,
      container,
    );

    expect(record?.text).toBe("@Planning session to review @README.md");
    expect(record?.chips).toEqual([
      { start: 0, end: 17, marker: PLANNING },
      { start: 28, end: 38, marker: README },
    ]);
  });

  it("records nothing when a pill's label is not in the copied text", () => {
    const { container, range } = message(`Ask ${pill(README, "@README.md")}`);

    expect(transcriptMentionCopy("Ask something else", range, container)).toBeNull();
  });

  it("records nothing for a pill the selection cuts through", () => {
    const { container, range } = message(`Ask ${pill(README, "@README.md")}`);
    const label = container.querySelector("span")!.firstChild!;
    range.setEnd(label, 5);

    expect(transcriptMentionCopy("Ask @READ", range, container)).toBeNull();
  });

  it("records nothing for a copy with no pills", () => {
    const { container, range } = message("Just plain words");

    expect(transcriptMentionCopy("Just plain words", range, container)).toBeNull();
  });

  it("records only the message's own pills, not an assistant's in the same selection", () => {
    const { container, range } = message(`Ask ${pill(PLANNING, "@Planning session")}`);
    const assistant = document.createElement("div");
    assistant.innerHTML = pill(README, "@README.md");
    document.body.append(assistant);
    range.setEndAfter(assistant);

    const record = transcriptMentionCopy("Ask \n@Planning session\n@README.md", range, container);

    expect(record?.chips.map((chip) => chip.marker)).toEqual([PLANNING]);
  });
});

// Stands in for the browser's ClipboardItem, which jsdom does not provide.
class FakeClipboardItem {
  items: Record<string, Blob>;
  constructor(items: Record<string, Blob>) {
    this.items = items;
  }
}

describe("copy events", () => {
  /** A sent message whose own copy records its pill, as the bubble's copy handler does. */
  function sentMessageCopied() {
    const { container, range } = message(`Ask ${pill(README, "@README.md")}`);
    container.addEventListener("copy", () => recordTranscriptMentionCopy(container));
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    return container;
  }

  it("keeps a recorded copy through its own event", () => {
    fireEvent.copy(sentMessageCopied());

    expect(matchMentionCopy("Ask @README.md")).not.toBeNull();
  });

  it("clears the record when a later copy of the same text records nothing", () => {
    fireEvent.copy(sentMessageCopied());
    const elsewhere = document.createElement("p");
    elsewhere.textContent = "Ask @README.md";
    document.body.append(elsewhere);

    fireEvent.copy(elsewhere);

    expect(matchMentionCopy("Ask @README.md")).toBeNull();
  });

  it.each([
    ["copyText", (text: string) => copyText(text), "writeText"],
    ["copyRichText", (text: string) => copyRichText({ html: `<p>${text}</p>`, text }), "write"],
  ])("clears the record when %s writes the same text", async (_helper, copy, method) => {
    fireEvent.copy(sentMessageCopied());
    const write = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      value: { [method]: write },
      configurable: true,
    });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    try {
      await copy("Ask @README.md");
    } finally {
      Reflect.deleteProperty(navigator, "clipboard");
      vi.unstubAllGlobals();
    }

    expect(write).toHaveBeenCalled();
    expect(matchMentionCopy("Ask @README.md")).toBeNull();
  });

  it.each([
    ["copyText", (text: string) => copyText(text), "writeText"],
    ["copyRichText", (text: string) => copyRichText({ html: `<p>${text}</p>`, text }), "write"],
  ])("keeps a copy made while %s's write is pending", async (_helper, copy, method) => {
    let finishWrite = () => {};
    const write = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishWrite = resolve;
        }),
    );
    Object.defineProperty(navigator, "clipboard", {
      value: { [method]: write },
      configurable: true,
    });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    try {
      const pending = copy("Other text");
      fireEvent.copy(sentMessageCopied());
      finishWrite();
      await pending;
    } finally {
      Reflect.deleteProperty(navigator, "clipboard");
      vi.unstubAllGlobals();
    }

    expect(matchMentionCopy("Ask @README.md")).not.toBeNull();
  });

  it("clears an unrecorded copy that follows a record made outside any copy", () => {
    rememberMentionCopy({ copiedText: "Ask @README.md", text: "Ask @README.md", chips: [] });
    const elsewhere = document.createElement("p");
    elsewhere.textContent = "Ask @README.md";
    document.body.append(elsewhere);

    fireEvent.copy(elsewhere);

    expect(matchMentionCopy("Ask @README.md")).toBeNull();
  });
});

describe("matchMentionCopy", () => {
  const record: MentionCopyRecord = {
    copiedText: "Ask\n@Planning\u00a0session\nto review",
    text: "Ask @Planning session to review",
    chips: [{ start: 4, end: 21, marker: PLANNING }],
  };

  it("matches a paste that differs only in line endings or NBSP", () => {
    rememberMentionCopy(record);

    expect(matchMentionCopy("Ask\n@Planning\u00a0session\nto review")).toBe(record);
    expect(matchMentionCopy("Ask\r\n@Planning\u00a0session\r\nto review")).toBe(record);
    expect(matchMentionCopy("Ask\n@Planning session\nto review")).toBe(record);
  });

  it("rejects a paste whose whitespace differs at all", () => {
    rememberMentionCopy(record);

    expect(matchMentionCopy("Ask @Planning session to review")).toBeNull();
    expect(matchMentionCopy("Ask\n@Planning  session\nto review")).toBeNull();
    expect(matchMentionCopy("Ask\n@Planning session\n to review")).toBeNull();
  });

  it("rejects a paste that differs in a non-whitespace character", () => {
    rememberMentionCopy(record);

    expect(matchMentionCopy("Ask\n@Planning session\nto review!")).toBeNull();
  });

  it("rejects a paste that drops a space from a copied command", () => {
    rememberMentionCopy({ copiedText: "echo a b", text: "echo a b", chips: [] });

    expect(matchMentionCopy("echo ab")).toBeNull();
  });

  it("rejects a re-indented multi-line paste, and matches the same lines with CRLF", () => {
    rememberMentionCopy({ copiedText: "def f():\n    return 1", text: "", chips: [] });

    expect(matchMentionCopy("def f():\n        return 1")).toBeNull();
    expect(matchMentionCopy("def f():\r\n    return 1")).not.toBeNull();
  });

  it("keeps only the latest copy", () => {
    const later: MentionCopyRecord = { copiedText: "@README.md", text: "@README.md", chips: [] };
    rememberMentionCopy(record);
    expect(matchMentionCopy(record.copiedText)).toBe(record);

    rememberMentionCopy(later);

    expect(matchMentionCopy(record.copiedText)).toBeNull();
    expect(matchMentionCopy(later.copiedText)).toBe(later);
  });

  it("matches nothing before a copy is remembered, or once a copy clears the record", () => {
    expect(matchMentionCopy(record.copiedText)).toBeNull();

    rememberMentionCopy(record);
    expect(matchMentionCopy(record.copiedText)).toBe(record);

    rememberMentionCopy(null);

    expect(matchMentionCopy(record.copiedText)).toBeNull();
  });
});
