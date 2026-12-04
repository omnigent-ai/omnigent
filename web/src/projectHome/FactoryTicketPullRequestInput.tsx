import { useId, useRef, useState } from "react";
import { GitPullRequestIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { submitOnCommandEnter } from "./factoryFormKeys";

/** The parent keeps the URL with the comment draft and submits both together. */
export function FactoryTicketPullRequestInput({
  value,
  onChange,
  disabled = false,
}: {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  const id = useId();
  const [expanded, setExpanded] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const shown = expanded || value.length > 0;
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <Button
        ref={trigger}
        type="button"
        variant="ghost"
        size="xs"
        className="self-start text-muted-foreground"
        disabled={disabled}
        aria-expanded={shown}
        aria-controls={id}
        onClick={() => {
          setExpanded(true);
          requestAnimationFrame(() => input.current?.focus());
        }}
      >
        <GitPullRequestIcon aria-hidden className="size-3.5" /> Attach PR
      </Button>
      {shown && (
        <div id={id} className="flex min-w-0 items-center gap-1">
          <Input
            ref={input}
            aria-label="Pull request URL"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            placeholder="Paste a pull request URL"
            value={value}
            disabled={disabled}
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !isImeCompositionKeyEvent(event)) event.preventDefault();
              submitOnCommandEnter(event);
            }}
          />
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            className="shrink-0"
            aria-label="Remove pull request"
            disabled={disabled}
            onClick={() => {
              onChange("");
              setExpanded(false);
              trigger.current?.focus();
            }}
          >
            <XIcon aria-hidden className="size-3.5" />
          </Button>
        </div>
      )}
    </div>
  );
}
