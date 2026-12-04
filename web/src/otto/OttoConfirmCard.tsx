// An "Ask first" card: Otto shows everything a change will send, and nothing happens until
// the person confirms. Cancel changes nothing; "Change…" cancels and hands them the chat box.
import { Button } from "@/components/ui/button";
import type { OttoPrompt } from "./ottoPrompts";

export type OttoPromptAnswer = "accept" | "decline" | "change";

const OUTCOME: Record<OttoPromptAnswer, string> = {
  accept: "Confirmed. Otto is doing it now.",
  decline: "Cancelled. Nothing changed.",
  change: "Cancelled. Tell Otto what to change.",
};

function fieldText(value: string | string[]): string {
  return typeof value === "string" ? value : value.map((entry) => `• ${entry}`).join("\n");
}

export function OttoConfirmCard({
  prompt,
  answered,
  busy,
  failed,
  onAnswer,
}: {
  prompt: OttoPrompt;
  /** How the person answered here, while the server still lists the prompt. */
  answered: OttoPromptAnswer | null;
  busy: boolean;
  failed: boolean;
  onAnswer: (answer: OttoPromptAnswer) => void;
}) {
  return (
    <section
      aria-label={`Ask first: ${prompt.title}`}
      className="ml-7 flex max-w-xl flex-col gap-2 rounded-xl border border-border p-3"
      data-testid="otto-confirm-card"
    >
      <p className="text-xs font-medium text-muted-foreground">Ask first</p>
      <h3 className="text-ui font-medium">{prompt.title}</h3>
      {prompt.requestedBy && (
        <p className="text-sm text-muted-foreground">{`The ${prompt.requestedBy} asked me to do this.`}</p>
      )}
      {prompt.project && (
        <p className="text-sm text-muted-foreground">{`In ${prompt.project.name}`}</p>
      )}
      {prompt.message && (
        <p className="whitespace-pre-wrap break-words text-sm">{prompt.message}</p>
      )}
      {prompt.fields.length > 0 && (
        <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-sm">
          {prompt.fields.map((field) => (
            <div key={field.key} className="contents">
              <dt className="text-muted-foreground">{field.label}</dt>
              <dd className="m-0 whitespace-pre-wrap break-words">{fieldText(field.value)}</dd>
            </div>
          ))}
        </dl>
      )}
      {prompt.items.length > 0 && (
        <div className="text-sm">
          <p className="text-muted-foreground">{`Sessions to archive (${prompt.items.length})`}</p>
          <ul className="list-disc pl-5">
            {prompt.items.map((item) => (
              <li key={item.id} className="break-words">
                {item.title}
              </li>
            ))}
          </ul>
        </div>
      )}
      {prompt.exactRequest && (
        <details className="text-sm">
          <summary className="cursor-pointer text-muted-foreground">Exact request</summary>
          <pre className="mt-1 whitespace-pre-wrap break-words rounded-md bg-muted p-2 text-xs">
            {prompt.exactRequest}
          </pre>
        </details>
      )}
      {answered ? (
        <p role="status" className="text-sm text-muted-foreground">
          {OUTCOME[answered]}
        </p>
      ) : (
        <div className="flex flex-wrap gap-1.5">
          <Button size="xs" disabled={busy} onClick={() => onAnswer("accept")}>
            Confirm
          </Button>
          <Button size="xs" variant="outline" disabled={busy} onClick={() => onAnswer("decline")}>
            Cancel
          </Button>
          <Button size="xs" variant="ghost" disabled={busy} onClick={() => onAnswer("change")}>
            Change…
          </Button>
        </div>
      )}
      {failed && (
        <p role="alert" className="text-sm text-destructive">
          Couldn't send your answer. Try again.
        </p>
      )}
    </section>
  );
}
