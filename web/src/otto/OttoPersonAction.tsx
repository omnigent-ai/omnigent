// The button on a "you do it" card. Otto drafted the action; pressing it runs it from this
// browser as the person's own request, so the server sees a person, never Otto.
import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { writeErrorMessage } from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import type { OttoPersonAction, PersonActionTicket } from "./ottoChat";
import { markPersonActionDone, personActionDone } from "./ottoPersonActionStore";
import { useRunOttoPersonAction } from "./ottoQueries";

function ticketName(ticket: PersonActionTicket): string {
  const number = ticket.number === null ? null : `T-${ticket.number}`;
  if (number && ticket.title) return `${number} · ${ticket.title}`;
  return number ?? (ticket.title || "this ticket");
}

/** Where the action lands, in the person's words: "T-12 · Pick a base branch in web-app". */
export function personActionWhere(action: OttoPersonAction): string {
  if (action.action === "factory_on") return action.project.name;
  return `${ticketName(action.ticket)} in ${action.project.name}`;
}

/** What the button does, before it's pressed. */
function intent(action: OttoPersonAction): string {
  switch (action.action) {
    case "post_comment":
      return `Posts this reply as you on ${personActionWhere(action)}.`;
    case "sign_off":
      return `Gives ${action.label} as you on ${personActionWhere(action)}.`;
    case "factory_on":
      return `Turns Factory on for ${action.project.name}: a ticket board and a team of roles whose sessions run as you.`;
  }
}

function buttonLabel(action: OttoPersonAction): string {
  switch (action.action) {
    case "post_comment":
      return "Post as me";
    case "sign_off":
      return `Give ${action.label}`;
    case "factory_on":
      return "Turn on Factory";
  }
}

function doneText(action: OttoPersonAction): string {
  switch (action.action) {
    case "post_comment":
      return `Posted as you on ${personActionWhere(action)}.`;
    case "sign_off":
      return `You gave ${action.label} on ${personActionWhere(action)}.`;
    case "factory_on":
      return `Factory is on for ${action.project.name}.`;
  }
}

/** What a sign-off answers and the commit it signs, as the server read them from the ticket. */
function SignOffContext({ action }: { action: Extract<OttoPersonAction, { action: "sign_off" }> }) {
  const { ask, approved } = action.ticket;
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-sm">
      <dt className="text-muted-foreground">Answers</dt>
      <dd className="m-0 whitespace-pre-wrap">{ask ?? "No open question on this ticket."}</dd>
      <dt className="text-muted-foreground">Commit</dt>
      <dd className="m-0">
        {approved ? (
          <code title={approved}>{approved.slice(0, 8)}</code>
        ) : (
          "No approved commit on this ticket."
        )}
      </dd>
    </dl>
  );
}

function failedText(action: OttoPersonAction, reason: string): string {
  const what =
    action.action === "post_comment"
      ? "post your reply"
      : action.action === "sign_off"
        ? `give ${action.label}`
        : "turn Factory on";
  return `Couldn't ${what}: ${reason} Try again.`;
}

export function OttoPersonActionView({
  cardId,
  action,
}: {
  /** The card's chat item, so a reload remembers it was done. */
  cardId: string;
  action: OttoPersonAction;
}) {
  const run = useRunOttoPersonAction();
  const [done, setDone] = useState(() => personActionDone(cardId));
  const [reply, setReply] = useState(action.action === "post_comment" ? action.text : "");
  const [editing, setEditing] = useState(false);
  const replyId = useId();

  if (done) {
    return (
      <p className="text-sm text-muted-foreground" role="status" data-testid="otto-person-done">
        {doneText(action)}
      </p>
    );
  }

  const trimmed = reply.trim();
  const press = () => {
    run.mutate(
      { action, text: action.action === "post_comment" ? trimmed : undefined },
      {
        onSuccess: () => {
          markPersonActionDone(cardId);
          setDone(true);
        },
      },
    );
  };
  const reason = run.error ? writeErrorMessage(run.error).replace(/\.?$/, ".") : "";

  return (
    <div className="flex flex-col gap-2" data-testid="otto-person-action">
      <p className="text-sm text-muted-foreground">{intent(action)}</p>
      {action.action === "sign_off" && <SignOffContext action={action} />}
      {action.action === "post_comment" &&
        (editing ? (
          <Textarea
            id={replyId}
            aria-label="Your reply"
            value={reply}
            onChange={(event) => setReply(event.target.value)}
            className="min-h-20 text-sm"
            autoFocus
          />
        ) : (
          <blockquote className="border-l-2 border-border pl-3 text-sm whitespace-pre-wrap">
            {reply}
          </blockquote>
        ))}
      <div className="flex flex-wrap gap-1.5">
        <Button
          type="button"
          size="xs"
          onClick={press}
          disabled={run.isPending || (action.action === "post_comment" && !trimmed)}
          aria-busy={run.isPending}
        >
          {buttonLabel(action)}
        </Button>
        {action.action === "post_comment" && (
          <Button
            type="button"
            size="xs"
            variant="outline"
            aria-expanded={editing}
            aria-controls={editing ? replyId : undefined}
            onClick={() => setEditing((value) => !value)}
          >
            {editing ? "Done editing" : "Edit"}
          </Button>
        )}
        {action.action === "sign_off" && action.ticket.href && (
          <Button asChild size="xs" variant="outline">
            <Link to={action.ticket.href} componentId="otto.card.ticket">
              {action.ticket.number === null ? "Open the ticket" : `Open T-${action.ticket.number}`}
            </Link>
          </Button>
        )}
      </div>
      {run.isError && (
        <p role="alert" className="text-sm text-destructive">
          {failedText(action, reason)}
        </p>
      )}
    </div>
  );
}
