// Otto's chat: only the person and Otto. Agent traffic never appears here; Otto's own
// tool use folds into one status line per turn, and what it messaged or heard from
// shows as quiet receipt lines under its message.
import { type FormEvent, type KeyboardEvent, type RefObject, useRef, useState } from "react";
import { ChevronRightIcon, SendIcon } from "lucide-react";

import { ProseMarkdown } from "@/components/blocks/ChatMarkdown";
import { OttoIcon } from "@/components/icons/OttoIcon";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Link } from "@/lib/routing";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import {
  type OttoCard,
  type OttoChatEntry,
  type OttoReceipt,
  type OttoStatusStep,
  statusSummary,
} from "./ottoChat";

function OttoAvatar({ working = false }: { working?: boolean }) {
  return (
    <OttoIcon className={cn("mt-0.5 size-5 shrink-0", working && "otto-working")} aria-hidden />
  );
}

function receiptText(receipt: OttoReceipt): string {
  const who = receipt.direction === "to" ? `Sent to ${receipt.label}` : `From ${receipt.label}`;
  return receipt.atMs === null
    ? who
    : `${who} · ${formatMessageTimestamp(Math.floor(receipt.atMs / 1000))}`;
}

function OttoMessage({
  entry,
  onOpenThread,
}: {
  entry: Extract<OttoChatEntry, { kind: "otto" }>;
  onOpenThread?: (counterpart: string) => void;
}) {
  return (
    <div className="flex gap-2" data-testid="otto-message">
      <OttoAvatar />
      <div className="flex min-w-0 flex-col gap-1">
        <ProseMarkdown className="text-ui">{entry.text}</ProseMarkdown>
        {entry.receipts.map((receipt) =>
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
      </div>
    </div>
  );
}

function PersonMessage({ text }: { text: string }) {
  return (
    <div className="flex justify-end" data-testid="person-message">
      <p className="max-w-[80%] rounded-2xl bg-muted px-3 py-2 text-ui whitespace-pre-wrap">
        {text}
      </p>
    </div>
  );
}

function StatusLine({ steps }: { steps: OttoStatusStep[] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="pl-7 text-sm text-muted-foreground">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="inline-flex items-center gap-1 rounded hover:text-foreground focus-visible:outline-2"
      >
        <ChevronRightIcon
          aria-hidden
          className={cn("size-3.5 transition-transform", open && "rotate-90")}
        />
        {statusSummary(steps)}
      </button>
      {open && (
        <ul className="mt-1 ml-5 list-disc">
          {steps.map((step) => (
            <li key={step.id}>{step.label}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

const CARD_INTRO: Record<OttoCard["kind"], string> = {
  ask_first: "Nothing happens until you confirm.",
  you_do_it: "Only you can do this.",
};

export function OttoCardView({ card }: { card: OttoCard }) {
  return (
    <section
      aria-label={card.title}
      className="ml-7 flex max-w-xl flex-col gap-2 rounded-xl border border-border p-3"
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
      {card.actions.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {card.actions.map((action, index) => (
            <Button
              key={action.href}
              asChild
              size="xs"
              variant={index === 0 ? "default" : "outline"}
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

export function OttoChatEntries({
  entries,
  onOpenThread,
}: {
  entries: OttoChatEntry[];
  /** Opens Activity at the thread with this counterpart, from a receipt line. */
  onOpenThread?: (counterpart: string) => void;
}) {
  return (
    <>
      {entries.map((entry) => {
        switch (entry.kind) {
          case "person":
            return <PersonMessage key={entry.id} text={entry.text} />;
          case "otto":
            return <OttoMessage key={entry.id} entry={entry} onOpenThread={onOpenThread} />;
          case "status":
            return <StatusLine key={entry.id} steps={entry.steps} />;
          case "card":
            return <OttoCardView key={entry.id} card={entry.card} />;
          case "error":
            return (
              <p key={entry.id} role="alert" className="pl-7 text-sm text-destructive">
                {entry.text}
              </p>
            );
        }
      })}
    </>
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
  return `Hi, I'm Otto. I keep an eye on your projects and show you only what needs you. ${needs} I'll always ask before I change anything.`;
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
      <div className="flex items-center gap-2 text-ui text-muted-foreground" role="status">
        <OttoAvatar working />
        Getting ready…
      </div>
    );
  }
  return (
    <div className="flex gap-2" data-testid="otto-greeting">
      <OttoAvatar />
      <div className="flex flex-col gap-2">
        <p className="text-ui">{greetingText(needsYouCount)}</p>
        <button
          type="button"
          aria-expanded={showLimits}
          onClick={() => setShowLimits((value) => !value)}
          className="self-start text-sm text-muted-foreground underline underline-offset-3 hover:text-foreground"
        >
          What I can and can't do
        </button>
        {showLimits && (
          <ul className="list-disc pl-5 text-sm text-muted-foreground">
            <li>I read your projects, tickets and sessions, and draft things for you.</li>
            <li>I message your own Leads and roles for you.</li>
            <li>I ask before I create, change or close anything.</li>
            <li>I never approve or sign off for you, push or publish, or share your work.</li>
          </ul>
        )}
        <div className="flex flex-wrap gap-1.5 pt-1">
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

export function OttoComposer({
  value,
  onChange,
  onSend,
  sending,
  inputRef,
}: {
  value: string;
  onChange: (value: string) => void;
  onSend: (text: string) => void;
  sending: boolean;
  inputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const fallbackRef = useRef<HTMLTextAreaElement>(null);
  const ref = inputRef ?? fallbackRef;
  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    const text = value.trim();
    if (!text || sending) return;
    onSend(text);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      submit();
    }
  };
  return (
    <form onSubmit={submit} className="flex items-end gap-2 rounded-2xl border border-border p-2">
      <Textarea
        ref={ref}
        aria-label="Message Otto"
        placeholder="Ask Otto…"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={onKeyDown}
        rows={1}
        autoFocus
        className="max-h-40 min-h-9 flex-1 resize-none border-0 shadow-none focus-visible:ring-0"
      />
      <Button type="submit" size="icon" aria-label="Send" disabled={!value.trim() || sending}>
        <SendIcon aria-hidden className="size-4" />
      </Button>
    </form>
  );
}
