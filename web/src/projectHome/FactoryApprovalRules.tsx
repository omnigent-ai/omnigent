import { ComposerHarnessTrigger } from "@/components/composer/ComposerControls";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
  DropdownMenuCheckboxItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { Link } from "@/lib/routing";
import { FactoryRuleMenu } from "./FactoryRuleMenu";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { randomUUID } from "@/lib/randomUUID";
import { Input } from "@/components/ui/input";
import {
  factoryKeys,
  updateWorkRules,
  writeErrorMessage,
  type ApprovalRule,
  type ApprovalCondition,
  type FactoryWorkRules,
  type FactorySettings,
} from "@/lib/factoryApi";

const requesters = {
  any: "Any requester",
  owner: "Requested by project owner",
  non_owner: "Requested by someone else",
  external: "External requester",
};
type DraftCondition = ApprovalCondition & { rowId: string };
type DraftRule = Omit<ApprovalRule, "when"> & { rowId: string; when: DraftCondition[] };

function editable(rule: ApprovalRule): DraftRule {
  return {
    ...rule,
    rowId: randomUUID(),
    when: rule.when.map((item) => ({ ...item, rowId: randomUUID() })),
  };
}

const any: ApprovalCondition = { kinds: [], risk: null, requester: "any" };

function signer(key: string) {
  if (key === "approved") return "Owner or reviewer · exact commit";
  if (key === "owner-ok") return "Owner · exact commit";
  if (key === "product-ok" || key === "risk-ok") return "Owner or Manager";
  return "Project owner";
}

function kindNames(condition: ApprovalCondition, work: FactoryWorkRules) {
  if (condition.no_kind) return "No kind";
  return condition.kinds
    .map((id) => work.kinds.find((kind) => kind.id === id)?.name ?? id)
    .join(", ");
}

function describe(condition: ApprovalCondition, work: FactoryWorkRules) {
  return (
    [
      kindNames(condition, work),
      condition.requester !== "any" && requesters[condition.requester],
      condition.risk !== null && (condition.risk ? "With risk" : "Without risk"),
    ]
      .filter(Boolean)
      .join(" · ") || "All tickets"
  );
}

function approvalDocument(work: FactoryWorkRules, draft: DraftRule[]): FactoryWorkRules {
  const approvals = draft.map(({ key, name, enabled, required, ask_at, when }) => ({
    key,
    name,
    enabled,
    required,
    ask_at,
    when: when.map(({ requester, kinds, no_kind, risk }) => ({ requester, kinds, no_kind, risk })),
  }));
  return { ...work, approvals };
}

function KindSelector({
  work,
  condition,
  edit,
}: {
  work: FactoryWorkRules;
  condition: ApprovalCondition;
  edit: (fields: Partial<ApprovalCondition>) => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <ComposerHarnessTrigger
          label="Ticket kinds"
          model={kindNames(condition, work) || "All tickets"}
          className="min-h-9 gap-1.5 text-foreground md:min-h-9"
        />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="min-w-56">
        <DropdownMenuCheckboxItem
          checked={!condition.no_kind && !condition.kinds.length}
          onSelect={() => edit({ no_kind: false, kinds: [] })}
        >
          All tickets
        </DropdownMenuCheckboxItem>
        <DropdownMenuCheckboxItem
          checked={condition.no_kind === true}
          onSelect={() => edit({ no_kind: true, kinds: [] })}
        >
          No kind
        </DropdownMenuCheckboxItem>
        {!!work.kinds.length && <DropdownMenuSeparator />}
        {work.kinds.map((kind) => (
          <DropdownMenuCheckboxItem
            key={kind.id}
            checked={condition.kinds.includes(kind.id)}
            onSelect={(event) => event.preventDefault()}
            onCheckedChange={(checked) =>
              edit({
                no_kind: false,
                kinds: checked
                  ? [...condition.kinds, kind.id]
                  : condition.kinds.filter((id) => id !== kind.id),
              })
            }
          >
            {kind.name}
          </DropdownMenuCheckboxItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function SoftwareTemplate({
  work,
  template,
  apply,
  remaining,
  busy,
}: {
  work: FactoryWorkRules;
  template: FactoryWorkRules;
  apply: (next: FactoryWorkRules) => void;
  remaining: number;
  busy: boolean;
}) {
  const [excluded, setExcluded] = useState<string[]>([]);
  const toggle = (id: string) =>
    setExcluded((previous) =>
      previous.includes(id) ? previous.filter((item) => item !== id) : [...previous, id],
    );
  // Preserve stable IDs on rename. Reuse a same-name custom kind on first import.
  const templateIds = new Set(template.kinds.map((kind) => kind.id));
  const conflicts: string[] = [];
  const resolved = template.kinds.map((kind) => {
    const sameId = work.kinds.find((item) => item.id === kind.id);
    if (sameId) return sameId;
    const matches = work.kinds.filter(
      (item) => item.name.trim().toLowerCase() === kind.name.toLowerCase(),
    );
    if (matches.length === 1 && !templateIds.has(matches[0].id)) return matches[0];
    if (matches.length) conflicts.push(kind.id);
    return kind;
  });
  const ids = new Map(template.kinds.map((kind, index) => [kind.id, resolved[index].id]));
  const availableKinds = resolved.filter(
    (kind) => !work.kinds.includes(kind) && !conflicts.includes(kind.id),
  );
  const additions = availableKinds.filter((kind) => !excluded.includes(kind.id));
  const kinds = [...work.kinds, ...additions];
  const availableRules = (template.approvals ?? [])
    .filter(
      (rule) =>
        !work.approvals?.some(
          (item) =>
            item.key === rule.key || item.name.trim().toLowerCase() === rule.name.toLowerCase(),
        ),
    )
    .map((rule) => ({
      ...rule,
      when: rule.when.map((condition) => ({
        ...condition,
        kinds: condition.kinds.map((id) => ids.get(id) ?? id),
      })),
    }));
  const applicable = (rule: ApprovalRule) =>
    rule.when.every((condition) =>
      condition.kinds.every((id) => kinds.some((kind) => kind.id === id)),
    );
  const selected = availableRules.filter(
    (rule) => applicable(rule) && !excluded.includes(rule.key),
  );
  return (
    <fieldset className="space-y-3" disabled={busy}>
      <p>Choose additions. Existing settings stay unchanged.</p>
      {!!conflicts.length && (
        <p>
          Rename the conflicting kinds to include{" "}
          {template.kinds
            .filter((kind) => conflicts.includes(kind.id))
            .map((kind) => kind.name)
            .join(", ")}
          .
        </p>
      )}
      {!!availableKinds.length && (
        <div className="flex flex-wrap gap-3">
          {availableKinds.map((kind) => (
            <label key={kind.id}>
              <input
                type="checkbox"
                checked={!excluded.includes(kind.id)}
                onChange={() => toggle(kind.id)}
              />{" "}
              {kind.name}
            </label>
          ))}
        </div>
      )}
      {availableRules.map((rule) => (
        <label key={rule.key} className="block">
          <input
            type="checkbox"
            disabled={!applicable(rule)}
            checked={selected.includes(rule)}
            onChange={() => toggle(rule.key)}
          />{" "}
          <strong>{rule.name}</strong> ·{" "}
          {rule.when
            .map((condition) => describe(condition, { ...template, kinds: resolved }))
            .join(" or ")}{" "}
          · {signer(rule.key)}
          {!applicable(rule) && " · Requires the template's Feature kind"}
        </label>
      ))}
      <p>
        These approvals ask before completing and reuse existing sign-off labels. You can edit or
        remove them later.
      </p>
      {selected.length > remaining && (
        <p role="alert">Select at most {remaining} more approvals.</p>
      )}
      <Button
        size="sm"
        disabled={selected.length > remaining || (!additions.length && !selected.length)}
        onClick={() =>
          apply({ ...work, kinds, approvals: [...(work.approvals ?? []), ...selected] })
        }
      >
        Apply template
      </Button>
    </fieldset>
  );
}

export function FactoryApprovalRules({
  projectId,
  work,
  template,
  limits,
  rules,
  fingerprint,
}: {
  projectId: string;
  work: FactoryWorkRules;
  template?: FactoryWorkRules;
  limits?: FactorySettings["approval_limits"];
  rules: ApprovalRule[];
  fingerprint?: string;
}) {
  const client = useQueryClient();
  const [preview, setPreview] = useState<string | null>(null);
  const [draft, setDraft] = useState<{ rules: DraftRule[]; fingerprint: string } | null>(null);
  const save = useMutation({
    mutationFn: ({ next, revision }: { next: FactoryWorkRules; revision: string }) =>
      updateWorkRules(projectId, next, revision),
    onError: () => client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) }),
    onSuccess: async (settings) => {
      const queryKey = factoryKeys.settings(projectId);
      await client.cancelQueries({ queryKey, exact: true });
      client.setQueryData(queryKey, settings);
      void client.invalidateQueries({ queryKey: ["project-config", projectId] });
      setPreview(null);
      setDraft(null);
    },
  });
  const remaining =
    (limits?.ordinary ?? 20) -
    (draft?.rules ?? rules).filter((rule) => rule.key !== limits?.confirmation_key).length;
  if (!draft || !fingerprint)
    return (
      <>
        <p>Choose when agents should ask for a decision. Pending approvals never block Done.</p>
        {!work.kinds.length && fingerprint && (
          <Link className="underline" to="?tab=rules&rules_section=kinds">
            Create a ticket kind
          </Link>
        )}
        {template && fingerprint && (
          <div className="space-y-2 rounded-lg border p-3">
            <Button
              variant="outline"
              size="sm"
              onClick={() => setPreview(preview ? null : fingerprint)}
              disabled={save.isPending}
            >
              {preview ? "Close preview" : "Preview Software development template"}
            </Button>
            {preview && preview !== fingerprint && (
              <p role="alert">
                Settings changed. Close and reopen the preview to review additions.
              </p>
            )}
            {preview && (
              <div hidden={preview !== fingerprint}>
                <SoftwareTemplate
                  work={work}
                  template={template}
                  remaining={remaining}
                  busy={save.isPending || preview !== fingerprint}
                  apply={(next) => save.mutate({ next, revision: preview })}
                />
                {save.isError && <p role="alert">{writeErrorMessage(save.error)}</p>}
              </div>
            )}
          </div>
        )}
        {rules.length === 0 && <p>No approvals configured.</p>}
        {rules.map((rule) => (
          <div className="space-y-1 border-t pt-3" key={rule.key}>
            <p className="break-words">
              <strong>{rule.name}</strong> ·{" "}
              {!rule.enabled
                ? "Disabled"
                : rule.required
                  ? rule.ask_at === "start"
                    ? "Before starting"
                    : "Before completing"
                  : "Informational"}
            </p>
            <p>{rule.when.map((condition) => describe(condition, work)).join(" or ")}</p>
            <p className="text-muted-foreground">{signer(rule.key)}</p>
          </div>
        ))}
        {fingerprint && (
          <Button
            variant="outline"
            size="sm"
            disabled={save.isPending}
            onClick={() => {
              save.reset();
              setPreview(null);
              setDraft({ rules: rules.map(editable), fingerprint });
            }}
          >
            Edit approvals
          </Button>
        )}
      </>
    );
  const current = draft.rules;
  const change = (next: DraftRule[]) => setDraft({ ...draft, rules: next });
  const stale = fingerprint !== draft.fingerprint;
  return (
    <fieldset disabled={save.isPending} className="space-y-3">
      <p>
        Renaming keeps existing decisions. Removing an approval keeps its history. Disable it to
        pause requests.
      </p>
      {draft.rules.map((rule, index) => {
        function update(fields: Partial<DraftRule>) {
          change(current.map((item, i) => (index === i ? { ...item, ...fields } : item)));
        }
        return (
          <fieldset key={rule.rowId} className="min-w-0 space-y-3 rounded-lg border p-3">
            <legend>Approval {index + 1}</legend>
            <label className="grid gap-1">
              Approval name
              <Input
                value={rule.name}
                maxLength={80}
                onChange={(e) => update({ name: e.target.value })}
              />
            </label>
            <p className="text-muted-foreground">{signer(rule.key)}</p>
            <div className="flex flex-wrap items-center gap-3">
              <label>
                <input
                  type="checkbox"
                  checked={rule.enabled}
                  onChange={(e) => update({ enabled: e.target.checked })}
                />{" "}
                Enabled
              </label>
              <div className="flex items-center gap-1">
                Ask when
                <FactoryRuleMenu
                  label="Ask when"
                  value={rule.required ? (rule.ask_at ?? "completion") : "info"}
                  options={{
                    info: "Informational",
                    start: "Before starting",
                    completion: "Before completing",
                  }}
                  onChange={(value) =>
                    update({
                      required: value !== "info",
                      ask_at: value === "start" ? "start" : "completion",
                    })
                  }
                />
              </div>
            </div>
            {rule.when.map((condition, position) => {
              function edit(fields: Partial<ApprovalCondition>) {
                update({
                  when: rule.when.map((item, i) =>
                    position === i ? { ...item, ...fields } : item,
                  ),
                });
              }
              return (
                <div key={condition.rowId} className="space-y-2 border-t pt-2">
                  <p>{position ? "Or when" : "Applies when"}</p>
                  <div className="flex flex-wrap gap-2">
                    <FactoryRuleMenu
                      label="Requester"
                      value={condition.requester}
                      options={requesters}
                      onChange={(value) =>
                        edit({ requester: value as ApprovalCondition["requester"] })
                      }
                    />
                    <FactoryRuleMenu
                      label="Risk label"
                      value={String(condition.risk)}
                      options={{ null: "Any risk", true: "With risk", false: "Without risk" }}
                      onChange={(value) =>
                        edit({ risk: value === "null" ? null : value === "true" })
                      }
                    />
                    <KindSelector work={work} condition={condition} edit={edit} />
                  </div>
                  {rule.when.length > 1 && (
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => update({ when: rule.when.filter((_, i) => i !== position) })}
                    >
                      Remove condition
                    </Button>
                  )}
                </div>
              );
            })}
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                size="sm"
                disabled={rule.when.length >= 8}
                onClick={() => update({ when: [...rule.when, { ...any, rowId: randomUUID() }] })}
              >
                Add alternative
              </Button>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => change(draft.rules.filter((_, i) => i !== index))}
              >
                Remove approval
              </Button>
            </div>
          </fieldset>
        );
      })}
      {stale && <p role="alert">Work rules changed. Cancel and reopen before saving.</p>}
      {save.isError && <p role="alert">{writeErrorMessage(save.error)}</p>}
      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="outline"
          disabled={remaining <= 0}
          onClick={() =>
            change([
              ...draft.rules,
              editable({ key: "", name: "", enabled: true, required: false, when: [any] }),
            ])
          }
        >
          Add approval
        </Button>
        <Button
          size="sm"
          disabled={stale || draft.rules.some((rule) => !rule.name.trim())}
          onClick={() =>
            save.mutate({ next: approvalDocument(work, draft.rules), revision: draft.fingerprint })
          }
        >
          Save approvals
        </Button>
        <Button size="sm" variant="ghost" onClick={() => setDraft(null)}>
          Cancel
        </Button>
      </div>
    </fieldset>
  );
}
