// Otto's own pieces of its chat: the avatar and greeting over it, the quiet receipt lines
// under its messages, and its cards.
import { type ReactNode, useState } from "react";

import { OttoIcon } from "@/components/icons/OttoIcon";
import { Button } from "@/components/ui/button";
import { Link } from "@/lib/routing";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import { OttoPersonActionView } from "./OttoPersonAction";
import type { OttoCard, OttoReceipt } from "./ottoChat";

function receiptText(receipt: OttoReceipt): string {
  const who = receipt.direction === "to" ? `Sent to ${receipt.label}` : `From ${receipt.label}`;
  return receipt.atMs === null
    ? who
    : `${who} · ${formatMessageTimestamp(Math.floor(receipt.atMs / 1000))}`;
}

/** Quiet lines under an Otto message: who it messaged or heard from, each opening Activity. */
export function OttoReceipts({
  receipts,
  onOpenThread,
}: {
  receipts: OttoReceipt[];
  onOpenThread?: (counterpart: string) => void;
}) {
  return (
    <>
      {receipts.map((receipt) =>
        onOpenThread ? (
          <button
            key={receipt.id}
            type="button"
            onClick={() => onOpenThread(receipt.label)}
            className="self-start text-left text-sm text-muted-foreground hover:text-foreground hover:underline"
            data-testid="otto-receipt"
            aria-label={`${receiptText(receipt)}. Show in Activity`}
          >
            ↳ {receiptText(receipt)}
          </button>
        ) : (
          <span
            key={receipt.id}
            className="text-sm text-muted-foreground"
            data-testid="otto-receipt"
          >
            ↳ {receiptText(receipt)}
          </span>
        ),
      )}
    </>
  );
}

const CARD_INTRO: Record<OttoCard["kind"], string> = {
  ask_first: "Nothing happens until you confirm.",
  you_do_it: "For you to do.",
};

export function OttoCardView({ id, card }: { id: string; card: OttoCard }) {
  return (
    <section
      aria-label={card.title}
      className="flex max-w-xl flex-col gap-2 rounded-xl border border-border p-3"
      data-testid="otto-card"
    >
      <h3 className="text-ui font-medium">{card.title}</h3>
      <p className="text-sm text-muted-foreground">{CARD_INTRO[card.kind]}</p>
      {card.requestedBy && (
        <p className="text-sm text-muted-foreground">{`${card.requestedBy} asked for this.`}</p>
      )}
      {card.fields.length > 0 && (
        <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-sm">
          {card.fields.map((field) => (
            <div key={field.label} className="contents">
              <dt className="text-muted-foreground">{field.label}</dt>
              <dd className="m-0">{field.value}</dd>
            </div>
          ))}
        </dl>
      )}
      {card.personAction && <OttoPersonActionView cardId={id} action={card.personAction} />}
      {card.actions.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {card.actions.map((action, index) => (
            <Button
              key={action.href}
              asChild
              size="xs"
              variant={index === 0 && !card.personAction ? "default" : "outline"}
            >
              <Link to={action.href} componentId="otto.card.open">
                {action.label}
              </Link>
            </Button>
          ))}
        </div>
      )}
    </section>
  );
}

/** Starter chips: one asks right away, the others start a message to finish. */
export const STARTER_CHIPS: { label: string; send?: string; draft?: string }[] = [
  { label: "What needs me?", send: "What needs me?" },
  { label: "Start a project", draft: "Start a project for " },
  { label: "Remind me…", draft: "Remind me " },
];

export function greetingText(needsYouCount: number): string {
  const needs =
    needsYouCount === 0
      ? "Nothing needs you right now."
      : needsYouCount === 1
        ? "One thing does right now, in Needs you."
        : `${needsYouCount} things do right now, in Needs you.`;
  return `Hi, I'm Otto. I keep an eye on your projects and show you only what needs you. ${needs} I work as you. In Ask mode, I check with you before I change things.`;
}

/**
 * Otto's avatar, large and centred over its chat as a session shows its agent, with anything
 * below it, such as the greeting on an empty chat.
 */
export function OttoChatHeader({
  working = false,
  children,
}: {
  working?: boolean;
  children?: ReactNode;
}) {
  return (
    <div
      className="flex shrink-0 flex-col items-center gap-3 px-4 pt-2"
      data-testid="otto-chat-header"
    >
      <span
        role="img"
        aria-label="Otto"
        className="m-1 flex size-20 items-center justify-center rounded-full border border-border/70 bg-background bg-radial from-background via-muted/30 to-muted shadow-sm ring-4 ring-muted/20"
      >
        <OttoIcon aria-hidden className={cn("size-12", working && "otto-working")} />
      </span>
      {children}
    </div>
  );
}

export function OttoGreeting({
  needsYouCount,
  starting,
  onSend,
  onDraft,
}: {
  needsYouCount: number;
  starting: boolean;
  onSend: (text: string) => void;
  onDraft: (text: string) => void;
}) {
  const [showLimits, setShowLimits] = useState(false);
  if (starting) {
    return (
      <p className="text-ui text-muted-foreground" role="status">
        Getting ready…
      </p>
    );
  }
  return (
    <div
      className="flex max-w-xl flex-col items-center gap-2 text-center"
      data-testid="otto-greeting"
    >
      <div className="flex flex-col items-center gap-2">
        <p className="text-ui">{greetingText(needsYouCount)}</p>
        <button
          type="button"
          aria-expanded={showLimits}
          onClick={() => setShowLimits((value) => !value)}
          className="text-sm text-muted-foreground underline underline-offset-3 hover:text-foreground"
        >
          What I can and can't do
        </button>
        {showLimits && (
          <ul className="list-disc pl-5 text-left text-sm text-muted-foreground">
            <li>
              I read your projects, tickets and sessions, set projects up, and hand work to their
              Leads and roles.
            </li>
            <li>
              In Ask mode, I check with you before I change things. In Auto, I make routine changes
              without asking.
            </li>
            <li>
              Only when you ask me here, I give your sign-offs, answer approval prompts in your
              other sessions, accept or dismiss mandates, and switch your sessions' modes.
            </li>
            <li>
              I never take another agent's message as your OK, change my own mode, or pick a mode
              that skips approval.
            </li>
            <li>
              Only you answer questions asked of you, share work, delete a project or turn Factory
              off.
            </li>
          </ul>
        )}
        <div className="flex flex-wrap justify-center gap-1.5 pt-1">
          {STARTER_CHIPS.map((chip) => (
            <Button
              key={chip.label}
              size="xs"
              variant="outline"
              onClick={() => (chip.send ? onSend(chip.send) : onDraft(chip.draft ?? ""))}
            >
              {chip.label}
            </Button>
          ))}
        </div>
      </div>
    </div>
  );
}
