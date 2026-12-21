import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  factoryKeys,
  updateWorkRules,
  writeErrorMessage,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { readFactorySettings } from "./useFactoryProject";

type Kind = FactoryWorkRules["kinds"][number];
function kindProblem(kind: Kind, bytes: number) {
  if (!kind.name.trim() || [...kind.name].length > 80)
    return "Enter a nonblank name of up to 80 characters.";
  if (bytes > 512) return "Shorten the start guidance to 512 UTF-8 bytes.";
  return null;
}

export function FactoryWorkRulesEditor({
  projectId,
  rules,
  canEdit,
  limitReached,
}: {
  projectId: string;
  rules: FactoryWorkRules;
  canEdit: boolean;
  limitReached?: boolean;
}) {
  const client = useQueryClient();
  const [loading, setLoading] = useState(false);
  const [retry, setRetry] = useState<{ id: string; remove: boolean } | null>(null);
  const [draft, setDraft] = useState<{
    remove: boolean;
    kind: Kind;
    original: FactoryWorkRules;
    fingerprint: string | undefined;
  } | null>(null);
  const save = useMutation({
    mutationFn: (next: Parameters<typeof updateWorkRules>[1]) =>
      updateWorkRules(projectId, next, draft?.fingerprint),
    onSuccess: async (settings) => {
      const queryKey = factoryKeys.settings(projectId);
      await client.cancelQueries({ queryKey, exact: true });
      client.setQueryData(queryKey, settings);
      void client.invalidateQueries({ queryKey: ["project-config", projectId] });
      setDraft(null);
    },
  });

  async function openEditor(id = "", remove = false) {
    setDraft(null);
    setLoading(true);
    setRetry(null);
    save.reset();
    try {
      // Saving replaces the entire registry, so every edit starts with a fresh read.
      const settings = await client.fetchQuery({
        queryKey: factoryKeys.settings(projectId),
        queryFn: () => readFactorySettings(projectId),
        staleTime: 0,
      });
      const original = settings.work_rules;
      if (!original || settings.work_rules_error) return;
      const kind = id ? original.kinds.find((item) => item.id === id) : { id: "", name: "" };
      if (kind) setDraft({ original, kind, remove, fingerprint: settings.work_rules_fingerprint });
    } catch {
      setRetry({ id, remove });
    } finally {
      setLoading(false);
    }
  }

  const busy = loading || save.isPending;
  const locked = busy || !!(draft && (draft.kind.id || draft.kind.name.trim()));
  function form({ kind, original, remove, fingerprint }: NonNullable<typeof draft>) {
    const saved = original.kinds.find((item) => item.id === kind.id);
    const changed = remove || JSON.stringify(kind) !== JSON.stringify(saved);
    const instructions = kind.start?.instructions ?? "";
    const bytes = new TextEncoder().encode(instructions).length;
    const references =
      original.approvals
        ?.filter((rule) => rule.when.some((condition) => condition.kinds.includes(kind.id)))
        .map((rule) => rule.name) ?? [];
    const problem =
      remove && references.length
        ? "Remove this kind from these approvals first: " + references.join(", ")
        : JSON.stringify(original) !== JSON.stringify(rules)
          ? "Work rules changed elsewhere. Cancel and reopen to see the latest rules."
          : kindProblem(kind, bytes);
    function edit(change: Partial<Kind>) {
      if (save.isError) save.reset();
      setDraft({ original, fingerprint, remove, kind: { ...kind, ...change } });
    }
    return (
      <fieldset disabled={busy} className="min-w-0 space-y-4 py-2">
        {remove ? (
          <p>Remove {kind.name} from the project? Existing tickets keep their labels.</p>
        ) : (
          <>
            <label className="grid gap-1">
              Kind name
              <Input value={kind.name} onChange={(event) => edit({ name: event.target.value })} />
            </label>
            <label className="grid gap-1">
              Start guidance
              <Textarea
                value={instructions}
                onChange={(event) =>
                  edit({ start: { ...kind.start, instructions: event.target.value } })
                }
              />
            </label>
            <p className="text-muted-foreground">
              {bytes}/512 UTF-8 bytes. Instructions are optional.
            </p>
          </>
        )}
        {problem && (kind.id || kind.name) && (
          <p role="alert" className="text-destructive">
            {problem}
          </p>
        )}
        {save.isError && (
          <p role="alert" className="text-destructive">
            {writeErrorMessage(save.error)}
          </p>
        )}
        <div className="flex gap-2">
          <Button
            size="sm"
            variant={remove ? "destructive" : "default"}
            disabled={!changed || !!problem || busy}
            onClick={() => {
              if (remove) save.mutate({ action: "remove", value: kind.id });
              else if (!saved)
                save.mutate({ action: "add", value: kind.name.trim(), start: kind.start });
              else
                save.mutate({
                  ...original,
                  kinds: original.kinds.map((item) => (item.id === kind.id ? kind : item)),
                });
            }}
          >
            {remove ? "Confirm removal" : saved ? "Save changes" : "Create kind"}
          </Button>
          <Button size="sm" variant="outline" onClick={() => setDraft(null)}>
            Cancel
          </Button>
        </div>
      </fieldset>
    );
  }
  return (
    <>
      {!rules.kinds.length && !draft && <p>No ticket kinds configured.</p>}
      {canEdit && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            {save.isSuccess && <p role="status">Changes saved</p>}
            {draft?.kind.id !== "" && (
              <Button
                size="sm"
                variant="outline"
                disabled={locked || limitReached}
                onClick={() => openEditor()}
              >
                {limitReached ? "Kind limit reached (32)" : "Add kind"}
              </Button>
            )}
          </div>
          {loading && <p role="status">Loading work rules…</p>}
          {retry && (
            <div role="alert">
              Couldn’t load work rules.{" "}
              <Button
                size="sm"
                variant="outline"
                onClick={() => openEditor(retry.id, retry.remove)}
              >
                Try again
              </Button>
            </div>
          )}
          {draft?.kind.id === "" && form(draft)}
        </>
      )}
      {(canEdit && draft ? draft.original : rules).kinds.map((kind) => (
        <div key={kind.id} className="space-y-1 border-t pt-3">
          <div className="flex items-center justify-between gap-2">
            <h4 className="font-medium break-words">{kind.name}</h4>
            {canEdit && draft?.kind.id !== kind.id && (
              <div className="flex gap-1">
                <Button
                  size="sm"
                  variant="outline"
                  aria-label={`Edit ${kind.name}`}
                  disabled={locked}
                  onClick={() => openEditor(kind.id)}
                >
                  Edit
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  aria-label={`Remove ${kind.name}`}
                  disabled={locked}
                  onClick={() => openEditor(kind.id, true)}
                >
                  Remove
                </Button>
              </div>
            )}
          </div>
          {canEdit && draft?.kind.id === kind.id ? (
            form(draft)
          ) : (
            <p className="whitespace-pre-wrap text-muted-foreground">
              {kind.start?.instructions || "No instructions."}
            </p>
          )}
        </div>
      ))}
    </>
  );
}
