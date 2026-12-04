import { afterEach, describe, expect, it, vi } from "vitest";
import { copyRichText, copyText } from "./clipboard";
import { matchMentionCopy, rememberMentionCopy, transcriptMentionCopy } from "./mentionCopy";

const session = '[Session: "Planning session" id=s_plan subagent=no]';
const file = "[Attached: README.md]";
const pill = (marker: string, label: string) =>
  `<span data-omnigent-mention="${marker.replace(/"/g, "&quot;")}" style="display:inline-flex">${label}</span>`;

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
  vi.unstubAllGlobals();
  Reflect.deleteProperty(navigator, "clipboard");
});

describe("mention copy matching and invalidation", () => {
  const record = {
    copiedText: "Ask\n@Planning\u00a0session",
    text: "Ask @Planning\u00a0session",
    chips: [],
  };
  const normalized = {
    ...record,
    copiedText: "Ask\n@Planning session",
    text: "Ask @Planning session",
  };

  it.each([
    ["Ask\r\n@Planning session", true],
    ["Ask\r@Planning\u00a0session", false],
    ["Ask @Planning session", false],
    ["Ask\n@Planning  session", false],
    ["Ask\n@Planning\tsession", false],
    ["Ask\n@Planningsession", false],
  ])("matches only normalized line endings and NBSP in %s", (text, matches) => {
    rememberMentionCopy(record);
    expect(matchMentionCopy(record.copiedText)).toEqual(normalized);
    expect(matchMentionCopy(text)).toEqual(matches ? normalized : null);
  });

  it("normalizes recorded CRLF but preserves standalone CR", () => {
    rememberMentionCopy({ ...record, copiedText: "Ask\r\n@Planning session" });
    expect(matchMentionCopy("Ask\n@Planning session")).toEqual(normalized);
    rememberMentionCopy({ ...record, copiedText: "Ask\r@Planning session" });
    expect(matchMentionCopy("Ask\r@Planning session")).not.toBeNull();
    expect(matchMentionCopy("Ask\n@Planning session")).toBeNull();
  });

  it.each(["copy", "cut"])("clears a later unrecorded %s even when propagation stops", (type) => {
    const parent = document.createElement("div");
    const target = document.createElement("span");
    target.textContent = record.copiedText;
    parent.append(target);
    document.body.append(parent);
    parent.addEventListener(type, (event) => event.stopImmediatePropagation(), true);
    rememberMentionCopy(record);
    expect(matchMentionCopy(record.copiedText)).toEqual(normalized);
    target.dispatchEvent(new Event(type, { bubbles: true }));
    expect(matchMentionCopy(record.copiedText)).toBeNull();
  });

  const writes = [
    ["copyText", (text: string) => copyText(text), "writeText"],
    ["copyRichText", (text: string) => copyRichText({ html: `<p>${text}</p>`, text }), "write"],
  ] as const;

  it.each(writes)(
    "clears before %s and preserves a copy made while it is pending",
    async (_name, copy, method) => {
      let finish!: () => void;
      const write = vi.fn(
        () =>
          new Promise<void>((resolve) => {
            finish = resolve;
          }),
      );
      Object.defineProperty(navigator, "clipboard", {
        value: { [method]: write },
        configurable: true,
      });
      vi.stubGlobal(
        "ClipboardItem",
        class {
          items: Record<string, Blob>;
          constructor(items: Record<string, Blob>) {
            this.items = items;
          }
        },
      );
      rememberMentionCopy(record);
      expect(matchMentionCopy(record.copiedText)).toEqual(normalized);
      const pending = copy(record.copiedText);
      expect(write).toHaveBeenCalledOnce();
      expect(matchMentionCopy(record.copiedText)).toBeNull();
      const target = document.createElement("span");
      document.body.append(target);
      target.addEventListener("copy", () => rememberMentionCopy(record));
      target.dispatchEvent(new Event("copy", { bubbles: true }));
      expect(matchMentionCopy(record.copiedText)).toEqual(normalized);
      finish();
      await pending;
      expect(matchMentionCopy(record.copiedText)).toEqual(normalized);
    },
  );
});

describe("transcriptMentionCopy", () => {
  it("maps Chrome's pill breaks to clean text and positions", () => {
    const { container, range } = message(
      `Ask ${pill(session, "@Planning session")} to review ${pill(file, "@README.md")}`,
    );
    expect(
      transcriptMentionCopy("Ask \n@Planning session\n to review \n@README.md", range, container),
    ).toEqual({
      copiedText: "Ask \n@Planning session\n to review \n@README.md",
      text: "Ask @Planning session to review @README.md",
      chips: [
        { start: 4, end: 21, marker: session },
        { start: 32, end: 42, marker: file },
      ],
    });
  });

  it.each([
    [
      `<em style="display:inline">Read</em>${pill(file, "@README.md")}`,
      "Read\n@README.md",
      "Read@README.md",
    ],
    [`<div>Intro</div>${pill(file, "@README.md")}`, "Intro\n@README.md", "Intro\n@README.md"],
    [`Ask <strong>${pill(file, "@README.md")}</strong>`, "Ask \n@README.md", "Ask @README.md"],
    [`Hello\n\n${pill(file, "@README.md")}`, "Hello\n\n\n@README.md", "Hello\n\n@README.md"],
    [`${pill(file, "@README.md")}\n\nHello`, "@README.md\n\n\nHello", "@README.md\n\nHello"],
    [`Hello<br>\n${pill(file, "@README.md")}`, "Hello\n@README.md", "Hello\n@README.md"],
    [`${pill(file, "@README.md")}\n<br>Hello`, "@README.md\nHello", "@README.md\nHello"],
    [
      `Hello<br>\n${pill(file, "@README.md")}<br>\nAfter`,
      "Hello\n@README.md\nAfter",
      "Hello\n@README.md\nAfter",
    ],
  ])("preserves block and br breaks but joins inline neighbours", (html, copied, expected) => {
    const { container, range } = message(html);
    const result = transcriptMentionCopy(copied, range, container);
    expect(result?.text).toBe(expected);
    expect(result?.chips).toEqual([
      {
        start: expected.indexOf("@README.md"),
        end: expected.indexOf("@README.md") + 10,
        marker: file,
      },
    ]);
  });

  it.each([
    ["both complete", 0, 10, "@Planning session\n and \n@README.md", [session, file]],
    ["first partial", 1, 10, "Planning session\n and \n@README.md", [file]],
    ["last partial", 0, 5, "@Planning session\n and \n@READ", [session]],
    ["both partial", 1, 5, "Planning session and @READ", null],
  ] as const)(
    "records whole labels with %s",
    (_case, firstOffset, lastOffset, copied, expected) => {
      const { container, range } = message(
        `${pill(session, "@Planning session")} and ${pill(file, "@README.md")}`,
      );
      const labels = container.querySelectorAll("span");
      range.setStart(labels[0]!.firstChild!, firstOffset);
      range.setEnd(labels[1]!.firstChild!, lastOffset);
      const record = transcriptMentionCopy(copied, range, container);
      expect(record?.chips.map((chip) => chip.marker) ?? null).toEqual(expected);
    },
  );

  it("rejects a label mismatch even if its non-space characters match", () => {
    const { container, range } = message(pill(session, "@Planning session"));
    expect(transcriptMentionCopy("@Planning session", range, container)?.chips).toHaveLength(1);
    expect(transcriptMentionCopy("@Planningsession", range, container)).toBeNull();
  });

  it("takes pills only from the copied bubble", () => {
    const { container, range } = message(`Ask ${pill(session, "@Planning session")}`);
    const other = document.createElement("div");
    other.innerHTML = pill(file, "@README.md");
    document.body.append(other);
    range.setEndAfter(other);
    expect(
      transcriptMentionCopy("Ask \n@Planning session\n@README.md", range, container)?.chips.map(
        (chip) => chip.marker,
      ),
    ).toEqual([session]);
  });
});
