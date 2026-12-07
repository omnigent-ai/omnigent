// The suggestions Otto attaches to a message it told the person. Each says what it is, why
// Otto is showing it and what it's based on, and offers four plain choices. A snooze, a
// dismissal or a "show less" rule is kept on the server, so it still shows after a reload.
import { useState } from "react";
import { ChevronDownIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import { Link } from "@/lib/routing";
import {
  type NewOttoRule,
  type OttoRule,
  RULE_TEXT_MAX_CHARS,
  clipRuleText,
  type SnoozeChoice,
  type SuggestionState,
  isValidRuleText,
  liveSuggestionState,
} from "./ottoApi";
import type { OttoSuggestion } from "./ottoChat";
import {
  useCreateOttoRule,
  useDismissSuggestion,
  useOttoRules,
  useSendToOtto,
  useSnoozeSuggestion,
} from "./ottoQueries";

const SNOOZE_CHOICES: { choice: SnoozeChoice; label: string }[] = [
  { choice: "hour", label: "1 hour" },
  { choice: "tomorrow", label: "Tomorrow" },
  { choice: "next_week", label: "Next week" },
];

/** A project's ID, as a link like `/projects/{id}` names it: 32 hex digits, dashes optional. */
const PROJECT_LINK = /^\/projects\/([0-9a-fA-F-]+)$/;

/** The project a suggestion's source links to by ID, so a rule can be about that project. */
function projectNamedBy(suggestion: OttoSuggestion): { id: string; name: string } | null {
  for (const source of suggestion.sources) {
    const match = PROJECT_LINK.exec(source.href);
    const id = match ? match[1].replaceAll("-", "").toLowerCase() : "";
    if (id.length === 32) return { id, name: source.label };
  }
  return null;
}

/** The line a suggestion shows in place of its controls, or null while it's still open. */
function settledLine(
  state: SuggestionState | undefined,
  savedRule: OttoRule | undefined,
  askedOtto: boolean,
): string | null {
  if (state?.state === "snoozed") {
    return state.untilMs === null
      ? "Snoozed"
      : `Snoozed until ${formatMessageTimestamp(Math.floor(state.untilMs / 1000))}`;
  }
  if (state?.state === "dismissed") return "Dismissed";
  if (savedRule) {
    if (savedRule.projectId !== null) return "Got it, I'll show less about that project";
    if (savedRule.triggerKind !== null) return "Got it, I'll show less of this";
    return "Got it, I'll remember that";
  }
  return askedOtto ? "Asked Otto to do this." : null;
}

function SuggestionItem({
  suggestion,
  sessionId,
}: {
  suggestion: OttoSuggestion;
  sessionId: string | null;
}) {
  const rules = useOttoRules();
  const send = useSendToOtto(sessionId);
  const snooze = useSnoozeSuggestion();
  const dismiss = useDismissSuggestion();
  const createRule = useCreateOttoRule();
  const [askedOtto, setAskedOtto] = useState(false);
  const [otherOpen, setOtherOpen] = useState(false);
  const [otherText, setOtherText] = useState("");

  const state = liveSuggestionState(rules.data?.suggestions[suggestion.id]);
  const savedRule = rules.data?.rules.find((rule) => rule.fromSuggestion === suggestion.id);
  const settled = settledLine(state, savedRule, askedOtto);
  const project = projectNamedBy(suggestion);
  const busy = send.isPending || snooze.isPending || dismiss.isPending || createRule.isPending;

  // Generated words can run past a rule's length; the person's own are capped by the field.
  const saveRule = (rule: Omit<NewOttoRule, "fromSuggestion">) =>
    createRule.mutate(
      { ...rule, text: clipRuleText(rule.text), fromSuggestion: suggestion.id },
      {
        onSuccess: () => setOtherOpen(false),
      },
    );

  let failure: string | null = null;
  if (send.isError) failure = "Couldn't send that to Otto. Try again.";
  else if (snooze.isError || dismiss.isError || createRule.isError)
    failure = "Couldn't save that. Try again.";

  return (
    <li
      className="flex flex-col gap-2 rounded-xl border border-border p-3"
      data-testid="otto-suggestion"
    >
      <p className="text-ui">{suggestion.text}</p>
      {suggestion.why && (
        <p className="text-sm text-muted-foreground">Why you're seeing this: {suggestion.why}</p>
      )}
      {suggestion.sources.length > 0 && (
        <p className="flex flex-wrap gap-x-3 text-sm">
          {suggestion.sources.map((source) => (
            <Link
              key={source.href}
              to={source.href}
              componentId="otto.suggestion.source"
              className="text-muted-foreground underline underline-offset-3 hover:text-foreground"
            >
              {source.label}
            </Link>
          ))}
        </p>
      )}
      {settled !== null ? (
        <p
          className="text-sm text-muted-foreground"
          role="status"
          data-testid="otto-suggestion-state"
        >
          {settled}
        </p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-1.5">
            <Button
              size="xs"
              disabled={busy || sessionId === null}
              onClick={() =>
                send.mutate(
                  { text: `Please do this: ${suggestion.text}` },
                  { onSuccess: () => setAskedOtto(true) },
                )
              }
              componentId="otto.suggestion.do_it"
            >
              Do it
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  size="xs"
                  variant="outline"
                  disabled={busy}
                  componentId="otto.suggestion.snooze"
                >
                  Snooze
                  <ChevronDownIcon aria-hidden className="size-3" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start">
                {SNOOZE_CHOICES.map(({ choice, label }) => (
                  <DropdownMenuItem
                    key={choice}
                    onSelect={() => snooze.mutate({ suggestionId: suggestion.id, choice })}
                  >
                    {label}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
            <Button
              size="xs"
              variant="ghost"
              disabled={busy}
              onClick={() => dismiss.mutate(suggestion.id)}
              componentId="otto.suggestion.dismiss"
            >
              Dismiss
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  size="xs"
                  variant="ghost"
                  disabled={busy}
                  componentId="otto.suggestion.less"
                >
                  Less like this
                  <ChevronDownIcon aria-hidden className="size-3" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start">
                <DropdownMenuLabel>Show less of:</DropdownMenuLabel>
                <DropdownMenuItem
                  onSelect={() =>
                    saveRule({
                      text: `Less like this: ${suggestion.text}`,
                      triggerKind: suggestion.trigger.kind,
                    })
                  }
                >
                  This kind of nudge
                </DropdownMenuItem>
                {project && (
                  <DropdownMenuItem
                    onSelect={() =>
                      saveRule({ text: `Less about ${project.name}`, projectId: project.id })
                    }
                  >
                    {`Anything about ${project.name}`}
                  </DropdownMenuItem>
                )}
                <DropdownMenuItem onSelect={() => setOtherOpen(true)}>
                  Something else…
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
          {otherOpen && (
            <form
              className="flex flex-col gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                if (isValidRuleText(otherText)) saveRule({ text: otherText.trim() });
              }}
            >
              <Input
                value={otherText}
                onChange={(event) => setOtherText(event.target.value)}
                maxLength={RULE_TEXT_MAX_CHARS}
                aria-label="What should Otto show less of?"
                componentId="otto.suggestion.less_other_text"
                autoFocus
              />
              <div className="flex gap-1.5">
                <Button
                  type="submit"
                  size="xs"
                  disabled={busy || !isValidRuleText(otherText)}
                  componentId="otto.suggestion.less_other_save"
                >
                  Save
                </Button>
                <Button
                  type="button"
                  size="xs"
                  variant="ghost"
                  onClick={() => {
                    setOtherOpen(false);
                    setOtherText("");
                  }}
                >
                  Cancel
                </Button>
              </div>
            </form>
          )}
        </>
      )}
      {failure && (
        <p role="alert" className="text-sm text-destructive">
          {failure}
        </p>
      )}
    </li>
  );
}

/** What a told message's suggestions look like under it: text, why, sources and four choices. */
export function OttoSuggestionControls({
  sessionId,
  suggestions,
}: {
  sessionId: string | null;
  suggestions: OttoSuggestion[];
}) {
  if (suggestions.length === 0) return null;
  return (
    <ul className="flex flex-col gap-2" data-testid="otto-suggestions">
      {suggestions.map((suggestion) => (
        <SuggestionItem key={suggestion.id} suggestion={suggestion} sessionId={sessionId} />
      ))}
    </ul>
  );
}
