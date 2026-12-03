// Reading a ticket's open ask: whom it waits on, from the viewer's side, and the
// choices its question lists explicitly. Nothing here guesses an answer.

import type { TicketAsk } from "@/lib/factoryApi";
import { personName } from "./factoryTicketLabels";

const OPTION_MAX_LENGTH = 60;

/** Whom an open ask waits on: the viewer, other people, or nobody the server named. */
export type AskAudience = { kind: "you" } | { kind: "others"; names: string[] } | { kind: "none" };

export function askAudience(ask: TicketAsk, viewerId: string | null): AskAudience {
  // The server never routes an ask to the person who raised it.
  const responders = (ask.responders ?? []).filter((id) => id !== ask.raised_by_user_id);
  if (viewerId !== null && responders.includes(viewerId)) return { kind: "you" };
  if (responders.length === 0) return { kind: "none" };
  return { kind: "others", names: responders.map(personName) };
}

/** "Waiting on Ann Lee", "Waiting on Ann Lee and 2 others", or the generic line. */
export function waitingOnText(audience: AskAudience): string {
  if (audience.kind === "you") return "Waiting on you";
  if (audience.kind === "none") return "Waiting on a person";
  const [first, ...rest] = audience.names;
  if (rest.length === 0) return `Waiting on ${first}`;
  return `Waiting on ${first} and ${rest.length} ${rest.length === 1 ? "other" : "others"}`;
}

function plain(markdown: string): string {
  return markdown
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/[*_`#>]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** A one-click answer: its short label, and the rest of its text as the button's detail. */
export interface DecisionOption {
  label: string;
  detail: string;
}

function splitOption(marker: string, text: string): DecisionOption {
  // "**Factory only** (recommended). The Lead files…" reads as "Factory only (recommended)".
  const full = plain(text);
  const [head = "", ...rest] = full.split(/(?<=[a-z0-9)])\. |: | — /i);
  const short = head.replace(/\.$/, "");
  const label = `${marker} ${short.length > OPTION_MAX_LENGTH ? `${short.slice(0, OPTION_MAX_LENGTH - 1)}…` : short}`;
  const detail = full
    .slice(head.length)
    .replace(/^(?:\.|:| —)\s*/, "")
    .trim();
  return { label, detail: rest.length ? detail : "" };
}

// "A. …", "B) …", "**C.** …": a lettered choice.
const LETTERED = /^\s*(?:[-*]\s+)?(?:\*\*)?([A-H])(?:\*\*)?[.):](?:\*\*)?\s+(.+)$/gm;
// "Option 1: …", "**Option B** — …": a named choice.
const NAMED =
  /^\s*(?:[-*]\s+)?(?:\*\*)?Option\s+([A-H]|\d{1,2})(?:\*\*)?\s*[.):—-]?(?:\*\*)?\s+(.+)$/gim;
const NUMBERED = /^\s*(\d+)[.)]\s+(.+)$/gm;
// Numbered items are choices only when the ask says to answer with a number.
const REPLY_WITH_NUMBER = /\b(?:reply|answer|respond|pick|choose)\b[^\n]*\b\d\b/i;
const YES_OR_NO = /\byes\s*(?:or|\/)\s*no\b/i;

/** The buttons a question offers, and the lines of the ask they were read from. */
function decisionChoices(question: string): { options: DecisionOption[]; lines: string[] } {
  const asks = question.includes("?") || REPLY_WITH_NUMBER.test(question);
  const pick = (pattern: RegExp, marker: (key: string) => string) => {
    const seen = new Set<string>();
    const options: DecisionOption[] = [];
    const lines: string[] = [];
    for (const [line, key = "", text = ""] of question.matchAll(pattern)) {
      const option = splitOption(marker(key), text);
      lines.push(line);
      if (seen.has(option.label)) continue;
      seen.add(option.label);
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
  if (YES_OR_NO.test(question)) {
    return {
      options: [
        { label: "Yes", detail: "" },
        { label: "No", detail: "" },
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

const RECOMMENDATION =
  /^\s*(?:[-*]\s+)?(?:\*\*)?(?:I(?:'d| would)?\s+recommend|Recommend(?:ed|ation)?)\b(?:\*\*)?[:\s]+(.+)$/im;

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

/**
 * The question to show: without the recommendation shown on its own and, when its
 * choices became buttons, without their lines or a "Reply with 1 or 2" line.
 */
export function questionStem(
  question: string,
  recommendationLine: string | null,
  asButtons: boolean,
): string {
  const { options, lines } = decisionChoices(question);
  const shownAsButtons = asButtons && options.length > 0;
  const hidden = new Set(shownAsButtons ? lines.map((line) => line.trim()) : []);
  if (recommendationLine) hidden.add(recommendationLine.trim());
  return question
    .split("\n")
    .filter(
      (line) => !hidden.has(line.trim()) && !(shownAsButtons && /^\s*reply with\b/i.test(line)),
    )
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/** The comment a one-click answer posts; the server routes it as the ask's answer. */
export function decisionComment(option: DecisionOption): string {
  return `Decision: ${option.label}`;
}
