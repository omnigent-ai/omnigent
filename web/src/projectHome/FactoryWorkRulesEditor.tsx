import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useProjectConfig } from "@/hooks/useConversations";
import {
  factoryKeys,
  updateWorkRules,
  writeErrorMessage,
  type FactoryLandingProfile,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { readFactorySettings } from "./useFactoryProject";

const workRuleSignOffs = [
  { name: "Review", label: "approved" },
  { name: "Product approval", label: "product-ok" },
  { name: "Risk approval", label: "risk-ok" },
  { name: "Owner approval", label: "owner-ok" },
] as const;

type Kind = FactoryWorkRules["kinds"][number];
const selectStyle = "min-w-0 rounded-md border bg-background p-2 disabled:opacity-60";

function kindProblem(kind: Kind, existing: Kind[], isNew: boolean, bytes: number) {
  if (isNew && !/^[a-z][a-z0-9_-]{0,63}$/.test(kind.id))
    return "Use 1–64 lowercase letters, digits, underscores or hyphens. Start with a letter.";
  if (isNew && existing.some((item) => item.id === kind.id))
    return "That kind ID is already registered.";
  if (!kind.name.trim() || [...kind.name].length > 80)
    return "Enter a nonblank name of up to 80 characters.";
  if (bytes > 512) return "Shorten the start guidance to 512 UTF-8 bytes.";
  return null;
}

function LandingFields({
  title,
  unified,
  format,
  saved,
  profile,
  onChange,
}: {
  title: string;
  format: number;
  unified: boolean;
  saved: FactoryLandingProfile | null | undefined;
  profile: FactoryLandingProfile | null;
  onChange: (profile: FactoryLandingProfile | null) => void;
}) {
  return (
    <fieldset className="min-w-0 space-y-3 rounded-lg border p-3">
      <legend className="px-1 font-medium">{title}</legend>
      <select
        aria-label={title}
        className={selectStyle + " w-full"}
        value={profile === null ? "unset" : profile.allowed ? "allowed" : "blocked"}
        disabled={saved?.allowed === false}
        onChange={({ target }) =>
          onChange(
            target.value === "unset"
              ? null
              : {
                  requires: format === 2 ? [] : ["approved"],
                  ...profile,
                  allowed: target.value === "allowed",
                },
          )
        }
      >
        {saved === null && <option value="unset">Unconfigured (blocked)</option>}
        <option value="allowed">Allowed</option>
        <option value="blocked">Blocked</option>
      </select>
      {profile && !unified && (
        <>
          <p className="text-muted-foreground">Required sign-offs</p>
          {workRuleSignOffs.map(({ label, name }) => (
            <label key={label} className="flex items-center gap-2">
              <Checkbox
                checked={profile.requires.includes(label)}
                disabled={label === "approved" || saved?.requires.includes(label)}
                onCheckedChange={(checked) =>
                  onChange({
                    ...profile,
                    requires: checked
                      ? [...profile.requires, label]
                      : profile.requires.filter((item) => item !== label),
                  })
                }
              />
              {name}
            </label>
          ))}
        </>
      )}
    </fieldset>
  );
}

export function FactoryWorkRulesEditor({
  projectId,
  rules,
  unified,
  active,
}: {
  projectId: string;
  rules: FactoryWorkRules;
  unified: boolean;
  active: boolean;
}) {
  const client = useQueryClient();
  // Factory settings expand defaults. Only the owner's project config distinguishes a saved registry.
  const config = useProjectConfig(active ? projectId : null);
  const factory = config.data && "factory" in config.data ? config.data.factory : null;
  const [loadState, setLoadState] = useState<"idle" | "loading" | "error">("idle");
  const [draft, setDraft] = useState<{
    index: number;
    kind: Kind;
    original: FactoryWorkRules;
    fingerprint: string | undefined;
  } | null>(null);
  const save = useMutation({
    mutationFn: (next: FactoryWorkRules) => updateWorkRules(projectId, next, draft?.fingerprint),
    onSuccess: async (settings) => {
      const queryKey = factoryKeys.settings(projectId);
      await client.cancelQueries({ queryKey, exact: true });
      client.setQueryData(queryKey, settings);
      void client.invalidateQueries({ queryKey: ["project-config", projectId] });
      setDraft(null);
    },
  });

  function select(original: FactoryWorkRules, index: number, fingerprint: string | undefined) {
    if (save.isError) save.reset();
    setDraft({ index, original, fingerprint, kind: original.kinds[index] ?? { id: "", name: "" } });
  }

  async function openEditor() {
    setLoadState("loading");
    try {
      // Saving replaces the entire registry, so every edit starts with a fresh read.
      const settings = await client.fetchQuery({
        queryKey: factoryKeys.settings(projectId),
        queryFn: () => readFactorySettings(projectId),
        staleTime: 0,
      });
      if (
        (settings.work_rules?.format === 1 || settings.work_rules?.format === 2) &&
        !settings.work_rules_error
      )
        select(settings.work_rules, 0, settings.work_rules_fingerprint);
      setLoadState("idle");
    } catch {
      setLoadState("error");
    }
  }

  const source = (
    <p className="text-muted-foreground">
      {save.isSuccess || (factory && typeof factory === "object" && "work_rules" in factory)
        ? "Saved project rules"
        : factory && typeof factory === "object" && !config.isError
          ? "Backend defaults · No work rules saved"
          : config.isPending
            ? "Checking work rule source…"
            : "Work rule source unavailable"}
    </p>
  );
  if (!draft)
    return (
      <div className="flex flex-wrap items-center justify-between gap-2">
        {source}
        {loadState === "error" && (
          <p role="alert" className="text-destructive">
            Couldn’t load work rules.
          </p>
        )}
        <Button variant="outline" size="sm" disabled={loadState === "loading"} onClick={openEditor}>
          {loadState === "loading"
            ? "Loading work rules…"
            : loadState === "error"
              ? "Try again"
              : "Edit work rules"}
        </Button>
      </div>
    );

  const { kind, index, original, fingerprint } = draft;
  const saved = original.kinds[index];
  const changed = JSON.stringify(kind) !== JSON.stringify(saved);
  const stale = JSON.stringify(original) !== JSON.stringify(rules);
  const instructions = kind.start?.instructions ?? "";
  const bytes = new TextEncoder().encode(instructions).length;
  const problem = stale
    ? "Work rules changed elsewhere. Cancel and reopen to see the latest rules."
    : kindProblem(kind, original.kinds, !saved, bytes);

  function edit(change: Partial<Kind>) {
    if (save.isError) save.reset();
    setDraft({ index, original, fingerprint, kind: { ...kind, ...change } });
  }
  return (
    <fieldset disabled={save.isPending} className="min-w-0 space-y-4 border-t py-3">
      {source}
      <label className="flex flex-col gap-1">
        Ticket kind
        <select
          className={selectStyle}
          value={index}
          disabled={changed || stale}
          onChange={(event) => select(original, Number(event.target.value), fingerprint)}
        >
          {original.kinds.map((item, position) => (
            <option key={item.id} value={position}>
              {item.name} ({item.id})
            </option>
          ))}
          <option value={original.kinds.length} disabled={original.kinds.length >= 32}>
            {original.kinds.length >= 32 ? "Kind limit reached (32)" : "Register custom kind"}
          </option>
        </select>
      </label>
      <p className="text-muted-foreground">
        Choose a kind or register a custom kind. Save or cancel before switching. Registered IDs
        cannot be changed or removed.
      </p>
      {!saved && (
        <label className="grid gap-1">
          Kind ID
          <Input value={kind.id} onChange={(event) => edit({ id: event.target.value })} />
        </label>
      )}
      <label className="grid gap-1">
        Kind name
        <Input value={kind.name} onChange={(event) => edit({ name: event.target.value })} />
      </label>
      <label className="flex items-center gap-2">
        <Checkbox
          checked={kind.file_by === "owner"}
          disabled={saved?.file_by === "owner"}
          onCheckedChange={(checked) => edit({ file_by: checked ? "owner" : "existing_editors" })}
        />
        Owner-only filing
      </label>
      <label className="grid gap-1">
        Start guidance
        <Textarea
          value={instructions}
          onChange={(event) => edit({ start: { ...kind.start, instructions: event.target.value } })}
        />
      </label>
      <p className="text-muted-foreground">
        {bytes}/512 UTF-8 bytes. Filing and start guidance do not change ticket permissions.
      </p>
      <div className="grid gap-3 @min-[36rem]/rules:grid-cols-2">
        <LandingFields
          format={original.format}
          unified={unified}
          title="Owner landing"
          saved={saved?.land?.owner}
          profile={
            kind.land?.owner ?? {
              allowed: true,
              requires: original.format === 2 ? [] : ["approved"],
            }
          }
          onChange={(owner) => edit({ land: { ...kind.land, owner } })}
        />
        <LandingFields
          format={original.format}
          unified={unified}
          title="Non-owner landing"
          saved={saved?.land?.non_owner ?? null}
          profile={kind.land?.non_owner ?? null}
          onChange={(non_owner) => edit({ land: { ...kind.land, non_owner } })}
        />
      </div>
      <p className="text-muted-foreground">
        {unified ? "Edit sign-offs under Approvals." : "Review (approved) is always required."} Once
        saved, owner-only filing and blocked landing cannot be relaxed here. An unconfigured profile
        blocks landing until you choose a policy.
      </p>
      {problem && (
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
          disabled={!changed || !!problem || save.isPending}
          onClick={() => {
            const kinds = [...original.kinds];
            kinds[index] =
              original.format === 2 && !saved
                ? {
                    ...kind,
                    land: { owner: { allowed: true, requires: [] }, non_owner: null, ...kind.land },
                  }
                : kind;
            save.mutate({ ...original, kinds });
          }}
        >
          Save work rules
        </Button>
        <Button size="sm" variant="outline" onClick={() => setDraft(null)}>
          Cancel
        </Button>
      </div>
    </fieldset>
  );
}
