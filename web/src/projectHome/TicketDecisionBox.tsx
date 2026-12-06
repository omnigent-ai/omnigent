// The open needs-human ask, at the top of a ticket: the question, who asked and
// when, its options as buttons, a way into the comment box, and the ask's evidence.
// Answering posts an ordinary comment, which the server routes as the answer.

import { type RefObject, useId, useLayoutEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { PlayIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { personName } from "@/components/chat/TicketUpdateCards";
import { SessionImage } from "@/components/SessionImage";
import {
  listTicketEvents,
  type TicketPendingSignOff,
  type TicketWaitingOn,
} from "@/lib/projectTicketsApi";
import { cn } from "@/lib/utils";
import { relativeTime } from "@/lib/relativeTime";
import { TicketMarkdown, splitTicketImages } from "./ticketImages";
import { needsWhom } from "./ticketWaitingOn";
import { type useProjectPersonaLookup, usePersonaForSession } from "./usePersonaSessions";

/** Most evidence thumbnails the box shows; the rest stay in the activity. */
const EVIDENCE_LIMIT = 3;
const OPTION_MAX_LENGTH = 60;

/** The text without its inline images, which the ask's evidence row shows instead. */
function withoutImages(markdown: string): string {
  return markdown.replace(/!\[[^\]]*\]\([^)]*\)/g, "");
}

function plain(markdown: string): string {
  return withoutImages(markdown)
    .replace(/\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/[*_`#>]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function askedAgo(raisedAtSeconds: number, nowMs: number): string {
  const ago = relativeTime(raisedAtSeconds * 1000, nowMs);
  return ago === "now" ? "just now" : `${ago} ago`;
}

/** A one-click answer: its short label, and the rest of its text for the button's detail. */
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

/**
 * The choices a question lists explicitly, as buttons: two or more lettered ("A. …") or
 * named ("Option 1: …") options, numbered items when the ask says to reply with a number,
 * or a yes-or-no question. A numbered plan or list of steps has no buttons; nothing is
 * ever guessed.
 */
export function decisionOptions(question: string): DecisionOption[] {
  return decisionChoices(question).options;
}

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
    ])
      if (choices && choices.options.length >= 2) return choices;
  }
  if (/\byes\s*(?:or|\/)\s*no\b/i.test(question))
    return {
      options: [
        { label: "Yes", detail: "" },
        { label: "No", detail: "" },
      ],
      lines: [],
    };
  return { options: [], lines: [] };
}

/**
 * The question to show: its text without embedded media. When the choices became
 * buttons, the lines they came from and a "Reply with 1 or 2" line are left out; other
 * lists, such as a numbered plan beside lettered choices, stay. Each button keeps its
 * option's full text, and "See the full ask" still shows every detail.
 */
export function questionStem(question: string, hasOptions: boolean): string {
  const text = splitTicketImages(question)
    .map((segment) => (segment.kind === "markdown" ? segment.text : ""))
    .join("\n");
  if (!hasOptions) return text.trim();
  const optionLines = new Set(decisionChoices(text).lines.map((line) => line.trim()));
  return text
    .split("\n")
    .filter((line) => !optionLines.has(line.trim()) && !/^\s*reply with\b/i.test(line))
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

const RECOMMENDATION =
  /^\s*(?:[-*]\s+)?(?:\*\*)?(?:I(?:'d| would)?\s+recommend|Recommend(?:ed|ation)?)\b(?:\*\*)?[:\s]+(.+)$/im;

/**
 * The ask's recommendation line ("I recommend A: it matches the web view."), its text,
 * and which option it picks, when it names one by its letter or number.
 */
export function askRecommendation(
  question: string,
  options: readonly DecisionOption[],
): { line: string; text: string; label: string | null } | null {
  const match = RECOMMENDATION.exec(question);
  if (!match) return null;
  const text = plain(match[1] ?? "");
  const key = /^(?:option\s+)?([A-H]|\d{1,2})\b/i.exec(text)?.[1]?.toUpperCase();
  const label =
    (key &&
      options.find(
        (option) =>
          option.label.startsWith(`${key}. `) || option.label.startsWith(`Option ${key}:`),
      )?.label) ||
    null;
  return { line: match[0], text, label };
}

/** The images and videos embedded in the ask's comment, newest last. */
export function askEvidence(text: string) {
  return splitTicketImages(text)
    .filter((segment) => segment.kind !== "markdown")
    .slice(0, EVIDENCE_LIMIT) as { kind: "image" | "video"; alt: string; path: string }[];
}

function useAskComment(projectId: string, ticketId: string, position: number | null) {
  return useQuery({
    queryKey: ["project-tickets", projectId, ticketId, "ask-event", position],
    queryFn: async () => {
      const page = await listTicketEvents(projectId, ticketId, (position as number) - 1);
      return page.data.find((event) => event.position === position) ?? null;
    },
    enabled: position !== null,
    staleTime: 60_000,
  });
}

function Evidence({
  items,
  onShowAsk,
}: {
  items: ReturnType<typeof askEvidence>;
  onShowAsk: () => void;
}) {
  if (items.length === 0) return null;
  return (
    <div className="flex flex-wrap gap-2" data-testid="ticket-decision-evidence">
      {items.map((item) =>
        item.kind === "image" ? (
          <SessionImage
            key={item.path}
            path={item.path}
            alt={item.alt}
            className="h-16 w-auto rounded-md border border-border object-cover"
          />
        ) : (
          <button
            key={item.path}
            type="button"
            onClick={onShowAsk}
            className="flex h-16 items-center gap-1.5 rounded-md border border-border bg-muted/40 px-3 text-xs text-muted-foreground hover:text-foreground"
            aria-label={`Play ${item.alt} in the ask`}
          >
            <PlayIcon aria-hidden className="size-4" />
            {item.alt}
          </button>
        ),
      )}
    </div>
  );
}

/** Markdown that opens with "Waiting on …:" on the question's first line, or above a list. */
function askWithTitle(title: string, question: string): string {
  const name = title.replace(/[\\`*_[\]<>#|~]/g, "\\$&");
  const opensBlock = /^\s*(?:[-*+]\s|\d+[.)]\s|#{1,6}\s|>|```|~~~|\|)/.test(question);
  return `${name}:${opensBlock ? "\n\n" : " "}${question}`;
}

/** Whether a clamped element cuts its text off, measured again as it resizes. */
function useCutOff(ref: RefObject<HTMLElement | null>, collapsed: boolean, text: string) {
  const [cutOff, setCutOff] = useState(false);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element || !collapsed) return;
    const measure = () => setCutOff(element.scrollHeight > element.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref, collapsed, text]);
  return cutOff;
}

function ShowMoreButton({
  expanded,
  controls,
  onToggle,
}: {
  expanded: boolean;
  controls: string;
  onToggle: () => void;
}) {
  return (
    <Button
      type="button"
      variant="link"
      size="sm"
      className="h-auto px-0 py-0.5 text-xs font-medium text-foreground/80 hover:text-foreground"
      aria-controls={controls}
      aria-expanded={expanded}
      onClick={onToggle}
    >
      {expanded ? "Show less" : "Show more"}
    </Button>
  );
}

/**
 * Someone else's ask, in grey: three lines, then "Show more" opens the whole question in
 * place, links and paragraphs included. A short ask shows no button.
 */
function WaitingOnAsk({ title, question }: { title: string; question: string }) {
  const [expanded, setExpanded] = useState(false);
  const textRef = useRef<HTMLParagraphElement>(null);
  const contentId = useId();
  const summary = plain(question);
  const cutOff = useCutOff(textRef, !expanded, summary);
  return (
    <div
      role="region"
      aria-label="Decision needed"
      data-testid="ticket-decision-waiting"
      className="rounded-md bg-muted/60 px-3 py-2 text-sm text-muted-foreground"
    >
      <div id={contentId}>
        {expanded ? (
          <TicketMarkdown className="text-sm leading-relaxed text-muted-foreground">
            {askWithTitle(title, question)}
          </TicketMarkdown>
        ) : (
          // The clamp sits inside the padding, so no clipped line shows below it.
          <p ref={textRef} className="line-clamp-3 leading-relaxed wrap-anywhere">
            {title}: {summary}
          </p>
        )}
      </div>
      {(cutOff || expanded) && (
        <ShowMoreButton
          expanded={expanded}
          controls={contentId}
          onToggle={() => setExpanded(!expanded)}
        />
      )}
    </div>
  );
}

/** The question asked of the viewer: six lines, then "Show more" for the rest of a long ask. */
function AskQuestion({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  const bodyRef = useRef<HTMLDivElement>(null);
  const contentId = useId();
  const cutOff = useCutOff(bodyRef, !expanded, text);
  return (
    <div>
      <div
        id={contentId}
        ref={bodyRef}
        data-testid="ticket-decision-question"
        className={cn(!expanded && "line-clamp-6")}
      >
        <TicketMarkdown className="text-[15px] font-semibold text-foreground [&_li]:font-semibold [&_p]:font-semibold">
          {text}
        </TicketMarkdown>
      </div>
      {(cutOff || expanded) && (
        <ShowMoreButton
          expanded={expanded}
          controls={contentId}
          onToggle={() => setExpanded(!expanded)}
        />
      )}
    </div>
  );
}

// A stable default, so the prop keeps its identity across renders.
const NO_PENDING_SIGN_OFFS: TicketPendingSignOff[] = [];

/**
 * The ticket's open ask. For someone it waits on: the full question, options as buttons,
 * a Reply action and the ask's evidence. For anyone else: one grey line.
 */
export function TicketDecisionBox({
  projectId,
  ticketId,
  waitingOn,
  viewerId,
  personaLookup,
  nowMs = Date.now(),
  answering,
  signOffOffered = false,
  requestedBy = null,
  pendingSignOffs = NO_PENDING_SIGN_OFFS,
  onAnswer,
  onAnswerInComment,
  onShowAsk,
}: {
  /** Who the work is for, named in the box as "for …". */
  requestedBy?: string | null;
  /** Sign-offs the ticket still owes, shown as their own row beside a question. */
  pendingSignOffs?: TicketPendingSignOff[];
  projectId: string;
  ticketId: string;
  waitingOn: TicketWaitingOn;
  viewerId: string | null;
  personaLookup: ReturnType<typeof useProjectPersonaLookup>;
  nowMs?: number;
  answering: boolean;
  /** The viewer can sign off right above; a "Yes" here wouldn't add the label the gate needs. */
  signOffOffered?: boolean;
  onAnswer: (text: string) => void;
  onAnswerInComment: (mention: string) => void;
  onShowAsk: (position: number) => void;
}) {
  const whom = needsWhom(waitingOn, viewerId);
  const persona = usePersonaForSession(waitingOn.raised_by_session_id ?? null, personaLookup);
  const ask = useAskComment(projectId, ticketId, waitingOn.ask_position ?? null);
  const question = (waitingOn.question ?? "").trim();
  const asker =
    persona ??
    (waitingOn.raised_by_user_id
      ? personName(waitingOn.raised_by_user_id)
      : waitingOn.raised_by_session_id
        ? "an agent"
        : null);
  const askText = typeof ask.data?.payload.text === "string" ? ask.data.payload.text : question;
  const showAsk = () => {
    if (typeof waitingOn.ask_position === "number") onShowAsk(waitingOn.ask_position);
  };

  if (whom?.kind !== "you") {
    if (!question || !whom) return null;
    // The server's question stops at 500 characters; the ask's own comment has all of it.
    const fullAsk = withoutImages(askText).trim();
    return <WaitingOnAsk title={whom.title} question={fullAsk || question} />;
  }

  const isQuestion = waitingOn.ask_kind === "question";
  // A sign-off ask is answered by its label; a plain question keeps its choices.
  const options = signOffOffered && !isQuestion ? [] : decisionOptions(askText || question);
  // Something to pick: option buttons, or on a sign-off ask the sign-off above.
  const hasChoices = options.length > 0 || (signOffOffered && !isQuestion);
  const evidence = askEvidence(askText);
  const recommendation = askRecommendation(askText || question, options);
  // The server's question stops at 500 characters; the ask's own comment has all of it.
  let questionText = questionStem(askText || question, options.length > 0);
  if (recommendation)
    questionText = questionText
      .split("\n")
      .filter((line) => line.trim() !== recommendation.line.trim())
      .join("\n")
      .trim();
  const forWhom = !requestedBy ? null : requestedBy === viewerId ? "you" : personName(requestedBy);
  const signOffRows = isQuestion ? pendingSignOffs : [];
  return (
    <section
      role="region"
      aria-label={isQuestion ? "Question for you" : "Decision needed"}
      data-testid="ticket-decision"
      className="space-y-2.5 rounded-lg border border-brand-accent/30 bg-brand-accent/[0.06] p-3 dark:bg-brand-accent/10"
    >
      <p className="text-xs">
        <span className="font-medium text-brand-accent">
          {isQuestion ? "Question for you" : "Decision needed"}
        </span>
        <span className="text-muted-foreground">
          {asker ? ` · ${isQuestion ? "from" : "asked by"} ${asker}` : ""}
          {isQuestion && forWhom && forWhom !== asker ? `, for ${forWhom}` : ""}
          {typeof waitingOn.raised_at === "number"
            ? ` · ${askedAgo(waitingOn.raised_at, nowMs)}`
            : ""}
        </span>
      </p>
      {questionText ? (
        <AskQuestion text={questionText} />
      ) : (
        <p className="text-[15px] font-medium text-foreground">
          This ticket needs your response; see the latest comment.
        </p>
      )}
      {recommendation && (
        <p className="text-sm text-muted-foreground" data-testid="ticket-decision-recommendation">
          Recommended: {recommendation.text}
        </p>
      )}
      {signOffOffered && !isQuestion && (
        <p className="text-sm text-muted-foreground" data-testid="ticket-decision-sign-off">
          Approve or decline with the sign-off above; that adds the label landing needs.
        </p>
      )}
      {options.length > 0 && (
        <div className="flex flex-col gap-1.5" data-testid="ticket-decision-options">
          {options.map((option) => {
            const recommended = option.label === recommendation?.label;
            return (
              <Button
                key={option.label}
                type="button"
                size="sm"
                variant="outline"
                title={option.detail ? `${option.label}: ${option.detail}` : undefined}
                className={cn(
                  "mobile-touch-target h-auto min-h-8 w-full justify-start gap-2 py-1.5 text-left whitespace-normal",
                  recommended && "border-brand-accent/60",
                )}
                disabled={answering}
                onClick={() => onAnswer(`Decision: ${option.label}`)}
              >
                <span className="flex min-w-0 flex-1 flex-col items-start gap-0.5">
                  <span>{option.label}</span>
                  {option.detail && (
                    <span className="line-clamp-2 text-xs font-normal text-muted-foreground">
                      {option.detail}
                    </span>
                  )}
                </span>
                {recommended && (
                  <span className="shrink-0 text-xs font-medium text-brand-accent">
                    Recommended
                  </span>
                )}
              </Button>
            );
          })}
        </div>
      )}
      <Evidence items={evidence} onShowAsk={showAsk} />
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
        {/* Writing a reply is the alternative only when there's something to pick. */}
        <Button
          type="button"
          variant={hasChoices ? "link" : "default"}
          size="sm"
          className={cn(hasChoices && "h-auto px-0")}
          data-testid="ticket-decision-comment"
          onClick={() => onAnswerInComment(persona ? `@${persona} ` : "")}
        >
          {hasChoices ? "Or reply in your own words" : "Reply"}
        </Button>
        {typeof waitingOn.ask_position === "number" && (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto px-0 text-muted-foreground"
            onClick={showAsk}
          >
            See the full ask
          </Button>
        )}
      </div>
      {signOffRows.map((signOff) => (
        <SignOffRow key={signOff.key} signOff={signOff} viewerId={viewerId} />
      ))}
    </section>
  );
}

const SIGN_OFF_NAMES: Record<string, string> = {
  "product-ok": "a product OK",
  "risk-ok": "a risk OK",
  "owner-ok": "the owner's OK",
};

/** A sign-off the ticket also owes, addressed to its approvers and not to the viewer. */
function SignOffRow({
  signOff,
  viewerId,
}: {
  signOff: TicketPendingSignOff;
  viewerId: string | null;
}) {
  const mine = viewerId !== null && signOff.approvers.includes(viewerId);
  const others = signOff.approvers.filter((user) => user !== viewerId).map(personName);
  const names =
    others.length > 1 ? `${others.slice(0, -1).join(", ")} or ${others.at(-1)}` : others[0];
  return (
    <div
      data-testid="ticket-decision-sign-off-row"
      className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 border-t border-brand-accent/20 pt-2 text-sm"
    >
      <span className="font-medium">Also needs {SIGN_OFF_NAMES[signOff.key] ?? signOff.key}</span>
      <span className="text-muted-foreground">
        {mine
          ? "You can give it with the sign-off above."
          : names
            ? `from ${names}. Not you.`
            : "Not you."}
      </span>
    </div>
  );
}
