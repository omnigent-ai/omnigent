// The ticket's open ask. For someone it waits on: the question, who asked and when,
// and the choices it lists as one-click answers. Other responders stay explicitly named.
// An answer is an ordinary comment; the server decides whether it answers the ask.

import { useState } from "react";
import { HandIcon } from "lucide-react";
import type { UseMutationResult } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { writeErrorMessage, type IdentityPage, type TicketAsk } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { TicketMarkdown } from "./FactoryTicketMarkdown";
import { rolesBySession } from "./FactoryTicketRoles";
import {
  askAudience,
  askAttentionText,
  askRecommendation,
  decisionComment,
  decisionOptions,
  questionStem,
} from "./factoryTicketDecision";
import { personLabel } from "./factoryTicketLabels";

const QUESTION_REASON = "question";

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
}: {
  ask: TicketAsk;
  viewerId: string | null;
  identities: IdentityPage | undefined;
  /** Whether the viewer may comment, which is how an answer is posted. */
  canAnswer: boolean;
  answer: UseMutationResult<unknown, Error, string>;
  /** Takes the viewer to the comment box, where a reply in their own words answers it too. */
  onReply?: () => void;
}) {
  // The ask a one-click answer went to; its buttons stay off until the ticket shows the next one.
  // An ask is known by where it was raised, when and what it asks; any of them may be absent.
  const askKey = `${ask.position ?? ""}|${ask.raised_at ?? ""}|${ask.question ?? ""}`;
  const [answeredAsk, setAnsweredAsk] = useState<string | null>(null);
  const answered = answeredAsk === askKey;
  const audience = askAudience(ask, viewerId);
  const question = (ask.question ?? "").trim();
  const isQuestion = ask.reason === QUESTION_REASON;
  const title = askAttentionText(ask, viewerId);
  if (audience.kind !== "you") {
    return (
      <section
        aria-label={title}
        data-testid="factory-ticket-waiting"
        className="flex flex-col gap-3 rounded-lg border border-border bg-muted/40 p-3"
      >
        <p className="flex items-start gap-2 text-sm font-semibold">
          <HandIcon aria-hidden className="mt-0.5 size-4 shrink-0" />
          {title}
        </p>
        {question && <p className="text-sm whitespace-pre-wrap">{question}</p>}
        {!isQuestion && <p className="text-sm">Required sign-off: {ask.reason}</p>}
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
  return (
    <section
      aria-label={title}
      data-testid="factory-ticket-decision"
      className="flex flex-col gap-3 rounded-lg border border-brand-accent/50 bg-brand-accent/[0.06] p-3 dark:bg-brand-accent/10"
    >
      <p className="flex items-start gap-2 text-sm font-semibold text-brand-accent">
        <HandIcon aria-hidden className="mt-0.5 size-4 shrink-0" />
        {title}
      </p>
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
      {stem ? (
        <TicketMarkdown className="rounded-md border border-brand-accent/20 bg-background/60 p-3 text-[15px] font-medium">
          {stem}
        </TicketMarkdown>
      ) : (
        <p className="text-sm font-medium">This ticket needs your response.</p>
      )}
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
          {options.length > 0 ? "Or reply in your own words" : "Reply in your own words"}
        </Button>
      )}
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
    </section>
  );
}
