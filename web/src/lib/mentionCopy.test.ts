import { afterEach, describe, expect, it } from "vitest";
import {
  matchMentionCopy,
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

  it("drops a line break that sits beside an inline element", () => {
    const { container, range } = message(
      `<em style="display: inline">Read</em>${pill(README, "@README.md")}`,
    );

    const record = transcriptMentionCopy("Read\n@README.md", range, container);

    expect(record?.text).toBe("Read@README.md");
  });

  it("keeps a line break that sits beside a block sibling", () => {
    const { container, range } = message(
      `<div style="display: block">Intro</div>${pill(README, "@README.md")}`,
    );

    const record = transcriptMentionCopy("Intro\n@README.md", range, container);

    expect(record?.text).toBe("Intro\n@README.md");
    expect(record?.chips).toEqual([{ start: 6, end: 16, marker: README }]);
  });

  it("keeps a line break that sits beside a <br>", () => {
    const { container, range } = message(`Hello<br>${pill(README, "@README.md")}`);

    const record = transcriptMentionCopy("Hello\n@README.md", range, container);

    expect(record?.text).toBe("Hello\n@README.md");
  });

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

describe("matchMentionCopy", () => {
  const record: MentionCopyRecord = {
    copiedText: "Ask \n@Planning session\n to review",
    text: "Ask @Planning session to review",
    chips: [{ start: 4, end: 21, marker: PLANNING }],
  };

  it("matches a paste whose non-whitespace characters equal the copy's", () => {
    rememberMentionCopy(record);

    expect(matchMentionCopy("Ask @Planning session to review")).toBe(record);
    expect(matchMentionCopy("Ask\r\n@Planning session\r\nto review")).toBe(record);
    expect(matchMentionCopy("Ask\u00a0@Planning\u00a0session to review")).toBe(record);
  });

  it("rejects a paste that differs in a non-whitespace character", () => {
    rememberMentionCopy(record);

    expect(matchMentionCopy("Ask @Planning session to review!")).toBeNull();
  });

  it("matches nothing before a copy is remembered", () => {
    expect(matchMentionCopy("Ask @Planning session to review")).toBeNull();
  });

  it("keeps only the latest copy", () => {
    const later: MentionCopyRecord = { copiedText: "@README.md", text: "@README.md", chips: [] };
    rememberMentionCopy(record);
    rememberMentionCopy(later);

    expect(matchMentionCopy("Ask @Planning session to review")).toBeNull();
    expect(matchMentionCopy("@README.md")).toBe(later);
  });

  it("matches nothing once a copy clears the record", () => {
    rememberMentionCopy(record);
    rememberMentionCopy(null);

    expect(matchMentionCopy("Ask @Planning session to review")).toBeNull();
  });
});
