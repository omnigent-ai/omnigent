// The ticket's open ask. For someone it waits on: the question, who asked and when,
// and the choices it lists as one-click answers. Other responders stay explicitly named.
// An answer is an ordinary comment; the server decides whether it answers the ask.
// A long question folds behind Show more, which shows the whole comment that raised it.

import { useId, useState, type ReactNode } from "react";
import { HandIcon } from "lucide-react";
import type { UseMutationResult } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { writeErrorMessage, type IdentityPage, type TicketAsk } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import type { LoadedTicketPullRequests } from "./FactoryTicketPullRequests";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { rolesBySession } from "./FactoryTicketRoles";
import {
  askAudience,
  askAttentionText,
  askRecommendation,
  decisionComment,
  choiceLines,
  decisionOptions,
  questionStem,
} from "./factoryTicketDecision";
import { personLabel } from "./factoryTicketLabels";

const QUESTION_REASON = "question";
const NO_PULL_REQUESTS: LoadedTicketPullRequests = { urls: [], complete: false };
/** The server keeps at most this many code points of a question (`ASK_QUESTION_MAX_CHARS`). */
const STORED_QUESTION_LIMIT = 500;

/** Characters as the server counts them: Unicode code points, not UTF-16 units. */
function codePointLength(text: string): number {
  return Array.from(text).length;
}

/**
 * The question as the server stored it, then, behind Show more, the whole comment that
 * raised it. A stored question at the server's limit may have been cut, so it can expand
 * even before that comment has loaded, and then it says the rest isn't loaded.
 */
function FoldedQuestion({
  stored,
  whole,
  cut,
  reachesStoredEnd = true,
  render,
}: {
  stored: string;
  whole: string | null;
  /** Whether the server's copy reached its limit, so the question may continue. */
  cut: boolean;
  /** Whether the shown stem kept the stored copy's final line. */
  reachesStoredEnd?: boolean;
  render: (text: string, incompleteAt: number | undefined) => ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const contentId = useId();
  const more = whole !== null ? whole !== stored : cut;
  const shown =
    expanded && whole !== null ? whole : more && !expanded && stored ? `${stored}…` : stored;
  const incompleteAt =
    cut && reachesStoredEnd && !(expanded && whole !== null) ? stored.length : undefined;
  return (
    <div className="flex flex-col items-start gap-1">
      {/* Remounts on each toggle, so the longer text doesn't linger after Show less. */}
      <div id={contentId} key={expanded ? "whole" : "stored"} className="w-full min-w-0">
        {render(shown, incompleteAt)}
        {expanded && whole === null && (
          <p className="mt-1 text-xs text-muted-foreground">
            The rest of this question hasn’t loaded here. See the full ask below.
          </p>
        )}
      </div>
      {more && (
        <Button
          type="button"
          variant="link"
          size="xs"
          className="h-auto px-0 text-muted-foreground hover:text-foreground"
          aria-controls={contentId}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? "Show less" : "Show more"}
        </Button>
      )}
    </div>
  );
}

function SeeFullAsk({
  position,
  onShowAsk,
}: {
  position: number;
  onShowAsk: (position: number) => void;
}) {
  return (
    <Button
      type="button"
      variant="link"
      size="sm"
      className="h-auto self-start px-0 text-muted-foreground hover:text-foreground"
      onClick={() => onShowAsk(position)}
    >
      See the full ask
    </Button>
  );
}

/** The highlighted card for something the ticket needs from a person, titled by its need. */
export function TicketAttentionCard({
  title,
  testId,
  className,
  children,
}: {
  title: string;
  testId?: string;
  className?: string;
  children: ReactNode;
}) {
  return (
    <section
      aria-label={title}
      data-testid={testId}
      className={cn(
        "flex flex-col gap-3 rounded-lg border border-brand-accent/50 bg-brand-accent/[0.06] p-3 dark:bg-brand-accent/10",
        className,
      )}
    >
      <p className="flex items-start gap-2 text-sm font-semibold text-brand-accent">
        <HandIcon aria-hidden className="mt-0.5 size-4 shrink-0" />
        {title}
      </p>
      {children}
    </section>
  );
}

function askerName(
  ask: TicketAsk,
  identities: IdentityPage | undefined,
  viewerId: string | null,
): string | null {
  if (ask.raised_by_user_id) return personLabel(ask.raised_by_user_id, viewerId);
  if (!ask.raised_by_session_id) return null;
  return rolesBySession(identities).get(ask.raised_by_session_id)?.name ?? "an agent";
}

const NAME_LIST = new Intl.ListFormat("en", { style: "long", type: "conjunction" });

export function FactoryTicketDecision({
  ask,
  viewerId,
  identities,
  canAnswer,
  answer,
  onReply,
  askText = null,
  onShowAsk,
  linkedPullRequests = NO_PULL_REQUESTS,
}: {
  ask: TicketAsk;
  linkedPullRequests?: LoadedTicketPullRequests;
  viewerId: string | null;
  identities: IdentityPage | undefined;
  /** Whether the viewer may comment, which is how an answer is posted. */
  canAnswer: boolean;
  answer: UseMutationResult<unknown, Error, string>;
  /** Takes the viewer to the comment box, where a reply in their own words answers it too. */
  onReply?: () => void;
  /** The whole text of the comment that raised the ask, once the timeline has loaded it. */
  askText?: string | null;
  /** Scrolls the timeline to the ask's comment and highlights it. */
  onShowAsk?: (position: number) => void;
}) {
  // The ask a one-click answer went to; its buttons stay off until the ticket shows the next one.
  // An ask is known by where it was raised, when and what it asks; any of them may be absent.
  const askKey = `${ask.position ?? ""}|${ask.raised_at ?? ""}|${ask.question ?? ""}`;
  const [answeredAsk, setAnsweredAsk] = useState<string | null>(null);
  const answered = answeredAsk === askKey;
  const audience = askAudience(ask, viewerId);
  const question = (ask.question ?? "").trim();
  // Measured on the server's copy as stored, before trimming or removing choice lines.
  const cut = codePointLength(ask.question ?? "") >= STORED_QUESTION_LIMIT;
  const isQuestion = ask.reason === QUESTION_REASON;
  const title = askAttentionText(ask, viewerId);
  const position = typeof ask.position === "number" ? ask.position : null;
  const seeFullAsk = position !== null && onShowAsk && (
    <SeeFullAsk position={position} onShowAsk={onShowAsk} />
  );
  if (audience.kind !== "you") {
    return (
      <section
        aria-label={title}
        data-testid="factory-ticket-waiting"
        className="flex flex-col gap-3 rounded-lg border border-brand-accent/25 bg-brand-accent/[0.03] p-3 dark:bg-brand-accent/5"
      >
        <p className="flex items-start gap-2 text-sm font-semibold">
          <HandIcon aria-hidden className="mt-0.5 size-4 shrink-0" />
          {title}
        </p>
        {question && (
          <FoldedQuestion
            key={askKey}
            stored={question}
            whole={askText}
            cut={cut}
            render={(text, incompleteAt) => (
              <TicketMarkdown linkedPullRequests={linkedPullRequests} incompleteAt={incompleteAt}>
                {text}
              </TicketMarkdown>
            )}
          />
        )}
        {!isQuestion && <p className="text-sm">Required sign-off: {ask.reason}</p>}
        {seeFullAsk}
      </section>
    );
  }
  const asker = askerName(ask, identities, viewerId);
  // The people the question waits on, never its asker; the title says it when that's only you.
  const responders = (ask.responders ?? []).filter((id) => id !== ask.raised_by_user_id);
  const forWhom =
    responders.length === 0 || (responders.length === 1 && responders[0] === viewerId)
      ? null
      : NAME_LIST.format(responders.map((id) => personLabel(id, viewerId)));
  // A sign-off ask is answered by adding its label, so its choices aren't buttons here;
  // someone who can't answer keeps the choices in the question.
  const options = isQuestion && canAnswer ? decisionOptions(question) : [];
  const recommendation = askRecommendation(question, options);
  const stem = questionStem(question, recommendation?.line ?? null, options.length > 0);
  // The whole ask hides only the exact lines the buttons were built from, so a choice that
  // continues past the stored cut, or a later line repeating a choice, stays readable.
  const wholeStem =
    askText === null
      ? null
      : questionStem(
          askText,
          recommendation?.line ?? null,
          options.length > 0,
          options.length > 0 ? choiceLines(question) : [],
        );
  return (
    <TicketAttentionCard title={title} testId="factory-ticket-decision">
      <p className="text-xs text-muted-foreground">
        {asker && `From ${asker}`}
        {forWhom && `${asker ? ", for" : "For"} ${forWhom}`}
        {typeof ask.raised_at === "number" && (
          <>
            {" · "}
            <SessionUpdatedLabel updatedAt={ask.raised_at} />
          </>
        )}
      </p>
      {/* Removing the choices can leave no question text, but a cut question still expands. */}
      <FoldedQuestion
        key={askKey}
        stored={stem}
        whole={wholeStem}
        cut={cut}
        reachesStoredEnd={stem.split("\n").at(-1)?.trim() === question.split("\n").at(-1)?.trim()}
        render={(text, incompleteAt) =>
          text ? (
            <TicketMarkdown
              linkedPullRequests={linkedPullRequests}
              incompleteAt={incompleteAt}
              className="rounded-md border border-brand-accent/20 bg-background/60 p-3 text-[15px] font-medium"
            >
              {text}
            </TicketMarkdown>
          ) : (
            <p className="text-sm font-medium">This ticket needs your response.</p>
          )
        }
      />
      {recommendation && (
        <p className="text-sm text-muted-foreground" data-testid="factory-ticket-recommendation">
          Recommended: {recommendation.text}
        </p>
      )}
      {!isQuestion && (
        <p className="text-sm text-muted-foreground">Required sign-off: {ask.reason}</p>
      )}
      {!canAnswer && (
        <p className="text-sm text-muted-foreground">
          Answering needs Editor access to this project.
        </p>
      )}
      {canAnswer && options.length > 0 && (
        <div className="flex flex-col gap-1.5" data-testid="factory-ticket-decision-options">
          {options.map((option) => {
            const recommended = option.label === recommendation?.label;
            return (
              <Button
                key={option.label}
                type="button"
                size="sm"
                variant="outline"
                title={option.detail ? `${option.label} ${option.detail}` : undefined}
                className={cn(
                  "h-auto min-h-8 w-full justify-start gap-2 py-1.5 text-left whitespace-normal",
                  recommended && "border-brand-accent/60",
                )}
                disabled={answer.isPending || answered}
                onClick={() =>
                  answer.mutate(decisionComment(option), {
                    onSuccess: () => setAnsweredAsk(askKey),
                  })
                }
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
      {canAnswer && isQuestion && onReply && !answered && (
        <Button
          type="button"
          variant="link"
          size="sm"
          className="h-auto self-start px-0 text-muted-foreground hover:text-foreground"
          onClick={onReply}
        >
          {options.length > 0 ? "Or reply in your own words" : "Reply"}
        </Button>
      )}
      {seeFullAsk}
      {answered && (
        <p role="status" className="text-sm text-muted-foreground">
          Answer posted.
        </p>
      )}
      {answer.isError && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(answer.error)}
        </p>
      )}
    </TicketAttentionCard>
  );
}
