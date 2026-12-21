// Reading a ticket's open ask: whom it waits on, from the viewer's side, and the
// choices its question lists explicitly. Nothing here guesses an answer.

import type { TicketAsk } from "@/lib/factoryApi";
import { personName } from "./factoryTicketLabels";

/** Whom an open ask waits on: the viewer, other people, or nobody the server named. */
export type AskAudience = { kind: "you" } | { kind: "others"; names: string[] } | { kind: "none" };

export function askAudience(ask: TicketAsk, viewerId: string | null): AskAudience {
  // The server never routes an ask to the person who raised it.
  const responders = (ask.responders ?? []).filter((id) => id !== ask.raised_by_user_id);
  if (viewerId !== null && responders.includes(viewerId)) return { kind: "you" };
  if (responders.length === 0) return { kind: "none" };
  return { kind: "others", names: responders.map(personName) };
}

/** Whether the card's open question waits on the viewer, which its hand mark says. */
export function askNeedsViewer(
  ask: TicketAsk | null | undefined,
  viewerId: string | null,
): boolean {
  return ask ? askAudience(ask, viewerId).kind === "you" : false;
}

/** A ticket ask's kind and actual audience; this offers no sign-off or permission action. */
export function askAttentionText(ask: TicketAsk, viewerId: string | null): string {
  const audience = askAudience(ask, viewerId);
  if (audience.kind === "you")
    return ask.reason === "question" ? "Question for you" : "Your sign-off is needed";
  if (audience.kind === "none")
    return ask.reason === "question" ? "Response needed" : "Sign-off needed";
  const kind = ask.reason === "question" ? "Question" : "Sign-off";
  return `${kind} · ${waitingOnText(audience)}`;
}

/** "Waiting on Ann Lee", "Waiting on Ann Lee and 2 others", or the generic line. */
export function waitingOnText(audience: AskAudience): string {
  if (audience.kind === "you") return "Waiting on you";
  if (audience.kind === "none") return "Response needed";
  const [first, ...rest] = audience.names;
  if (rest.length === 0) return `Waiting on ${first}`;
  return `Waiting on ${first} and ${rest.length} ${rest.length === 1 ? "other" : "others"}`;
}

function plain(markdown: string): string {
  // Only Markdown's own syntax goes; "C#", "feature_flag" or "a > b" keep every character.
  return markdown
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/(\*\*|__)(.+?)\1/g, "$2")
    .replace(/(^|[\s(])\*([A-Za-z0-9](?:[^*\n]*?[A-Za-z0-9])?)\*(?=$|[\s).,!?:;])/g, "$1$2")
    .replace(/(^|[\s(])_([A-Za-z0-9](?:[^\n]*?[A-Za-z0-9])?)_(?=$|[\s).,!?:;])/g, "$1$2")
    .replace(/`([^`]*)`/g, "$1")
    .replace(/^\s*(?:#{1,6}\s+|>\s*)/, "")
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * A one-click answer: its label (the marker and first phrase), the rest of its text as
 * detail, and its whole text as written, which the answer posts.
 */
export interface DecisionOption {
  label: string;
  detail: string;
  text: string;
}

function splitOption(marker: string, text: string): DecisionOption {
  // "**Factory only** (recommended). The Lead files…" reads as "Factory only (recommended)".
  const full = plain(text);
  const [head = "", ...rest] = full.split(/(?<=[a-z0-9)])\. |: | — /i);
  const detail = full
    .slice(head.length)
    .replace(/^(?:\.|:| —)\s*/, "")
    .trim();
  return {
    label: `${marker} ${head.replace(/\.$/, "")}`,
    detail: rest.length ? detail : "",
    text: `${marker} ${text.trim()}`,
  };
}

// "A. …", "B) …", "**C.** …": a lettered choice.
const LETTERED = /^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?([A-H])(?:\*\*)?[.):](?:\*\*)?[ \t]+(.+)$/gm;
// "Option 1: …", "**Option B** — …": a named choice.
const NAMED =
  /^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?Option[ \t]+([A-H]|\d{1,2})(?:\*\*)?[ \t]*[.):—-]?(?:\*\*)?[ \t]+(.+)$/gim;
const NUMBERED = /^[ \t]*(\d+)[.)][ \t]+(.+)$/gm;
// Numbered items are choices only when a line says to answer with one, e.g. "Reply with
// 1 or 2"; "Should we choose 2 reviewers?" doesn't. The same line is hidden with the buttons.
const REPLY_WITH_NUMBER =
  /^\s*(?:please\s+)?(?:reply|answer|respond|pick|choose)(?:\s+(?:with|using)\s+(?:a|the|one)\s+number\b|(?:\s+(?:with|using))?\s+\d{1,2}(?:\s*(?:,|or|\/)\s*\d{1,2})+\b)/im;
// "Reply with A or B" next to lettered choices, hidden with their buttons too; the
// letters stay capitals so "Pick a or b" in prose isn't one.
const REPLY_WITH_LETTER =
  /^\s*(?:[Pp]lease\s+)?(?:[Rr]eply|[Aa]nswer|[Rr]espond|[Pp]ick|[Cc]hoose)(?:\s+(?:with|using))?\s+[A-H](?:\s*(?:,|or|\/)\s*[A-H])+\b/m;
const YES_OR_NO = /\byes\s*(?:or|\/)\s*no\b/i;

/** The buttons a question offers, and the lines of the ask they were read from. */
function decisionChoices(question: string): { options: DecisionOption[]; lines: string[] } {
  const asks =
    question.includes("?") || REPLY_WITH_NUMBER.test(question) || REPLY_WITH_LETTER.test(question);
  const pick = (pattern: RegExp, marker: (key: string) => string) => {
    const seen = new Set<string>();
    const options: DecisionOption[] = [];
    const lines: string[] = [];
    for (const [line, key = "", text = ""] of question.matchAll(pattern)) {
      const option = splitOption(marker(key), text);
      // A repeated label isn't a button, so its line stays in the question's text.
      if (seen.has(option.label)) continue;
      seen.add(option.label);
      lines.push(line);
      options.push(option);
    }
    return { options, lines };
  };
  if (asks) {
    for (const choices of [
      pick(NAMED, (key) => `Option ${key.toUpperCase()}:`),
      pick(LETTERED, (key) => `${key.toUpperCase()}.`),
      REPLY_WITH_NUMBER.test(question) ? pick(NUMBERED, (key) => `${key}.`) : null,
    ]) {
      if (choices && choices.options.length >= 2) return choices;
    }
  }
  if (asks && YES_OR_NO.test(question)) {
    return {
      options: [
        { label: "Yes", detail: "", text: "Yes" },
        { label: "No", detail: "", text: "No" },
      ],
      lines: [],
    };
  }
  return { options: [], lines: [] };
}

/**
 * The choices a question lists explicitly: two or more lettered ("A. …") or named
 * ("Option 1: …") options, numbered items when the ask says to reply with a number,
 * or a yes-or-no question. A numbered plan or list of steps offers none.
 */
export function decisionOptions(question: string): DecisionOption[] {
  return decisionChoices(question).options;
}

/** The source lines of *question* that its choice buttons show. */
export function choiceLines(question: string): string[] {
  return decisionChoices(question).lines;
}

// "I recommend A, …" or "Recommended: A"; a bare "Recommended …" needs its colon, so a
// question such as "Recommended reviewers for this PR?" isn't read as one.
const RECOMMENDATION =
  /^\s*(?:[-*]\s+)?(?:\*\*)?(?:I(?:'d| would)?\s+recommend\b(?:\*\*)?:?|Recommend(?:ed|ation)?(?:\*\*)?:)(?:\*\*)?\s+(.+)$/im;

/**
 * The ask's recommendation line ("I recommend A: it matches the web view."), its text,
 * and the option it picks when it names one by letter or number.
 */
export function askRecommendation(
  question: string,
  options: readonly DecisionOption[],
): { line: string; text: string; label: string | null } | null {
  const match = RECOMMENDATION.exec(question);
  if (!match) return null;
  const text = plain(match[1] ?? "");
  // "A:", "B,", "Option 2." name a choice; "a staged rollout" or "2 reviewers" don't.
  const key = /^(?:[Oo]ption\s+)?([A-H]|\d{1,2})(?=[.):,]|\s+[-—–]\s|$)/.exec(text)?.[1];
  const label =
    (key &&
      options.find(
        (option) =>
          option.label.startsWith(`${key}. `) || option.label.startsWith(`Option ${key}:`),
      )?.label) ||
    null;
  return { line: match[0], text, label };
}

/** A line that is only an instruction to answer with a choice, such as "Reply with 1 or 2." */
function isReplyInstruction(line: string): boolean {
  const whole = (pattern: RegExp, flags: string) =>
    new RegExp(`${pattern.source}\\s*[.!:]?\\s*$`, flags).test(line);
  return whole(REPLY_WITH_NUMBER, "i") || whole(REPLY_WITH_LETTER, "");
}

/**
 * The question to show: without the recommendation shown on its own and, when its
 * choices became buttons, without their lines or a "Reply with 1 or 2" line.
 */
export function questionStem(
  question: string,
  recommendationLine: string | null,
  asButtons: boolean,
  buttonLines?: readonly string[],
): string {
  const { options, lines } = decisionChoices(question);
  const shownAsButtons = asButtons && options.length > 0;
  // Only lines the buttons show are removed; given *buttonLines*, exactly those lines.
  const hidden = new Set(shownAsButtons ? (buttonLines ?? lines).map((line) => line.trim()) : []);
  if (recommendationLine) hidden.add(recommendationLine.trim());
  return question
    .split("\n")
    .filter((line) => !hidden.has(line.trim()) && !(shownAsButtons && isReplyInstruction(line)))
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/** The comment a one-click answer posts, with the option's whole text; the server routes it. */
export function decisionComment(option: DecisionOption): string {
  return `Decision: ${option.text}`;
}
