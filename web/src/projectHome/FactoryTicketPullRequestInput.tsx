import type { FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { writeErrorMessage } from "@/lib/factoryApi";

/** The ticket's PR section keeps this URL draft independently of its comment. */
export function FactoryTicketPullRequestInput({
  id,
  value,
  onChange,
  onAttach,
  onCancel,
  pending = false,
  error,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  onAttach: (url: string) => void;
  onCancel: () => void;
  pending?: boolean;
  error?: unknown;
}) {
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!pending && value.trim()) onAttach(value.trim());
  }
  return (
    <form
      id={id}
      aria-label="Attach pull request"
      onSubmit={submit}
      className="flex min-w-0 flex-col gap-2 rounded-md border border-border/60 p-2"
    >
      <Input
        id={`${id}-url`}
        aria-label="Pull request URL"
        aria-invalid={!!error}
        aria-describedby={error ? `${id}-error` : undefined}
        inputMode="url"
        autoComplete="off"
        spellCheck={false}
        placeholder="Paste a pull request URL"
        value={value}
        readOnly={pending}
        onChange={(event) => {
          if (!pending) onChange(event.target.value);
        }}
        onKeyDown={(event) => {
          if (isImeCompositionKeyEvent(event)) return;
          if (event.key === "Enter") {
            event.preventDefault();
            if (!event.repeat) event.currentTarget.form?.requestSubmit();
          } else if (event.key === "Escape" && !pending) {
            event.preventDefault();
            onCancel();
          }
        }}
      />
      {error != null && (
        <p id={`${id}-error`} role="alert" className="text-sm text-destructive">
          {writeErrorMessage(error)}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-1">
        <Button type="button" variant="ghost" size="xs" disabled={pending} onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" size="xs" disabled={pending || !value.trim()}>
          {pending ? "Attaching…" : "Attach"}
        </Button>
      </div>
    </form>
  );
}
