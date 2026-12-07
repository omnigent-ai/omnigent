// Settings → General → Otto: what Otto knows about the person, from what they told it to show
// less of. Each rule can be edited or deleted, and says quietly what it applies to.
import { useState } from "react";

import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  type OttoRule,
  RULE_TEXT_MAX_CHARS,
  type SuggestionKind,
  isValidRuleText,
} from "./ottoApi";
import { useDeleteOttoRule, useOttoEnabled, useOttoRules, useUpdateOttoRule } from "./ottoQueries";

const KIND_LABELS: Record<SuggestionKind, string> = {
  brief: "Your daily brief",
  ask_waiting: "Questions waiting on you",
  session_waiting: "Sessions waiting on you",
  automation_failing: "Failing automations",
  ticket_stalled: "Stalled tickets",
  sessions_idle: "Idle sessions",
};

/** What a rule applies to, in a few plain words. */
export function ruleAppliesTo(rule: OttoRule): string {
  if (rule.triggerKind !== null && rule.projectId !== null) {
    return `${KIND_LABELS[rule.triggerKind]}, in one project`;
  }
  if (rule.projectId !== null) return "One project";
  if (rule.triggerKind !== null) return KIND_LABELS[rule.triggerKind];
  return "All of Otto's suggestions";
}

function RuleRow({ rule }: { rule: OttoRule }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(rule.text);
  const update = useUpdateOttoRule();
  const remove = useDeleteOttoRule();

  if (editing) {
    return (
      <li
        className="flex flex-col gap-2 rounded-xl border border-border p-3"
        data-testid="otto-rule"
      >
        <form
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (!isValidRuleText(draft)) return;
            update.mutate(
              { ruleId: rule.id, text: draft.trim() },
              { onSuccess: () => setEditing(false) },
            );
          }}
        >
          <Input
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            maxLength={RULE_TEXT_MAX_CHARS}
            aria-label="What Otto knows"
            componentId="otto.memory.edit_text"
            autoFocus
          />
          <div className="flex gap-1.5">
            <Button
              type="submit"
              size="xs"
              disabled={update.isPending || !isValidRuleText(draft)}
              componentId="otto.memory.save"
            >
              Save
            </Button>
            <Button
              type="button"
              size="xs"
              variant="ghost"
              onClick={() => {
                setDraft(rule.text);
                setEditing(false);
              }}
            >
              Cancel
            </Button>
          </div>
          {update.isError && (
            <p role="alert" className="text-sm text-destructive">
              Couldn't save that change. Try again.
            </p>
          )}
        </form>
      </li>
    );
  }

  return (
    <li className="flex flex-col gap-1" data-testid="otto-rule">
      <p className="text-ui">{rule.text}</p>
      <p className="text-sm text-muted-foreground">Applies to: {ruleAppliesTo(rule)}</p>
      <div className="flex gap-1.5 pt-1">
        <Button
          size="xs"
          variant="outline"
          onClick={() => {
            setDraft(rule.text);
            update.reset();
            setEditing(true);
          }}
          componentId="otto.memory.edit"
        >
          Edit
        </Button>
        <Button
          size="xs"
          variant="ghost"
          disabled={remove.isPending}
          onClick={() => remove.mutate(rule.id)}
          componentId="otto.memory.delete"
        >
          Delete
        </Button>
      </div>
      {remove.isError && (
        <p role="alert" className="text-sm text-destructive">
          Couldn't delete that. Try again.
        </p>
      )}
    </li>
  );
}

export function OttoMemoryGroup() {
  const enabled = useOttoEnabled();
  const rules = useOttoRules();
  if (!enabled) return null;
  return (
    <SettingsGroup title="What I know about you" testId="settings-group-otto-memory">
      {rules.isError ? (
        <div role="alert" className="flex flex-col items-start gap-2 text-sm">
          <span>Couldn't load what Otto knows.</span>
          <Button size="xs" variant="outline" onClick={() => void rules.refetch()}>
            Try again
          </Button>
        </div>
      ) : rules.data === undefined ? (
        <p className="text-sm text-muted-foreground" aria-busy="true">
          Loading…
        </p>
      ) : rules.data.rules.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          Nothing yet. When you tell Otto to show less of something, it appears here.
        </p>
      ) : (
        <ul className="flex flex-col gap-3">
          {rules.data.rules.map((rule) => (
            <RuleRow key={rule.id} rule={rule} />
          ))}
        </ul>
      )}
    </SettingsGroup>
  );
}
