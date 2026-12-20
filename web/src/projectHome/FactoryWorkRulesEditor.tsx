import { FactoryRuleMenu } from "./FactoryRuleMenu";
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
function describeProfile(value: FactoryLandingProfile | null | undefined, unified: boolean) {
  if (value === undefined) return "Not available yet";
  if (value === null) return "Not configured; no landing allowance is configured";
  if (unified) return value.allowed ? "Allowed" : "Not allowed";
  return `${value.allowed ? "Allowed" : "Not allowed"}; configured requirements: ${value.requires.join(", ")}`;
}

function kindProblem(kind: Kind, bytes: number) {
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
      <FactoryRuleMenu
        label={title}
        value={profile === null ? "unset" : profile.allowed ? "allowed" : "blocked"}
        options={{
          ...(saved === null ? { unset: "Unconfigured (blocked)" } : {}),
          allowed: "Allowed",
          blocked: "Blocked",
        }}
        disabled={saved?.allowed === false}
        onChange={(value) =>
          onChange(
            value === "unset"
              ? null
              : {
                  requires: format === 2 ? [] : ["approved"],
                  ...profile,
                  allowed: value === "allowed",
                },
          )
        }
      />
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
  owner,
  customIds,
  limitReached,
  unified,
  active,
}: {
  projectId: string;
  rules: FactoryWorkRules;
  owner: boolean;
  customIds?: string[];
  limitReached?: boolean;
  unified: boolean;
  active: boolean;
}) {
  const client = useQueryClient();
  // Factory settings expand defaults. Only the owner's project config distinguishes a saved registry.
  const config = useProjectConfig(owner && active ? projectId : null);
  const factory = config.data && "factory" in config.data ? config.data.factory : null;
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
  const busy = loading || save.isPending;
  const locked = busy || !!(draft && (draft.kind.id || draft.kind.name.trim()));
  function form({ kind, original, remove, fingerprint }: NonNullable<typeof draft>) {
    const saved = original.kinds.find((item) => item.id === kind.id);
    const changed = remove || JSON.stringify(kind) !== JSON.stringify(saved);
    const instructions = kind.start?.instructions ?? "";
    const bytes = new TextEncoder().encode(instructions).length;
    const problem =
      JSON.stringify(original) !== JSON.stringify(rules)
        ? "Work rules changed elsewhere. Cancel and reopen to see the latest rules."
        : kindProblem(kind, bytes);
    function edit(change: Partial<Kind>) {
      if (save.isError) save.reset();
      setDraft({ original, fingerprint, remove, kind: { ...kind, ...change } });
    }
    return (
      <fieldset disabled={busy} className="min-w-0 space-y-4 py-2">
        {remove ? (
          <p>
            Remove {kind.name} from the project? Existing tickets keep their labels. Removed kinds
            still count toward the limit of 32.
          </p>
        ) : (
          <>
            <label className="grid gap-1">
              Kind name
              <Input value={kind.name} onChange={(event) => edit({ name: event.target.value })} />
            </label>
            {saved && (
              <>
                <label className="flex items-center gap-2">
                  <Checkbox
                    checked={kind.file_by === "owner"}
                    disabled={saved?.file_by === "owner"}
                    onCheckedChange={(checked) =>
                      edit({ file_by: checked ? "owner" : "existing_editors" })
                    }
                  />
                  Owner-only filing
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
                  {bytes}/512 UTF-8 bytes. Filing and start guidance do not change ticket
                  permissions.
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
                    onChange={(profile) => edit({ land: { ...kind.land, owner: profile } })}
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
                  {unified
                    ? "Edit sign-offs under Approvals."
                    : "Review (approved) is always required."}{" "}
                  Once saved, owner-only filing and blocked landing cannot be relaxed here. An
                  unconfigured profile blocks landing until you choose a policy.
                </p>
              </>
            )}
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
              else if (!saved) save.mutate({ action: "add", value: kind.name.trim() });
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
      {owner && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2">
            {source}
            {customIds && draft?.kind.id !== "" && (
              <Button
                size="sm"
                variant="outline"
                disabled={locked || limitReached}
                onClick={() => openEditor()}
              >
                {limitReached ? "Kind limit reached (32 including removed kinds)" : "Add kind"}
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
      {(owner && draft ? draft.original : rules).kinds.map((kind) => (
        <div key={kind.id} className="space-y-1 border-t pt-3">
          <div className="flex items-center justify-between gap-2">
            <h4 className="font-medium break-words">{kind.name}</h4>
            {owner && draft?.kind.id !== kind.id && (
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
                {customIds?.includes(kind.id) && (
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Remove ${kind.name}`}
                    disabled={locked}
                    onClick={() => openEditor(kind.id, true)}
                  >
                    Remove
                  </Button>
                )}
              </div>
            )}
          </div>
          {owner && draft?.kind.id === kind.id ? (
            form(draft)
          ) : (
            <>
              <p>
                Filing:{" "}
                {kind.file_by === "owner"
                  ? "Owner"
                  : kind.file_by === "existing_editors"
                    ? "Existing Editors"
                    : "Not available yet"}
              </p>
              <p className="whitespace-pre-wrap">
                {kind.start?.instructions === undefined
                  ? "Start guidance: Not available yet"
                  : kind.start.instructions || "No start guidance configured."}
              </p>
              <p>
                Owner landing profile (configured): {describeProfile(kind.land?.owner, unified)}
              </p>
              <p>
                Non-owner landing profile (configured):{" "}
                {describeProfile(kind.land?.non_owner, unified)}
              </p>
            </>
          )}
        </div>
      ))}
    </>
  );
}
