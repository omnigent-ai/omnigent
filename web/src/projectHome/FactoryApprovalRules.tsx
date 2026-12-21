import { ComposerHarnessTrigger } from "@/components/composer/ComposerControls";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
  DropdownMenuCheckboxItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { Link, useSearchParams } from "@/lib/routing";
import { FactoryRuleMenu } from "./FactoryRuleMenu";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { randomUUID } from "@/lib/randomUUID";
import { Switch } from "@/components/ui/switch";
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
type DraftRule = Omit<ApprovalRule, "when"> & { when: DraftCondition[] };

function editable(rule: ApprovalRule): DraftRule {
  return {
    ...rule,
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

const timing = {
  info: "Show only",
  start: "Ask before starting",
  completion: "Ask before completing",
};

function action(rule: ApprovalRule) {
  return rule.required ? (rule.ask_at ?? "completion") : "info";
}

function savedRule({ when, ...rule }: DraftRule): ApprovalRule {
  return {
    ...rule,
    name: rule.name.trim(),
    when: when.map(({ requester, kinds, no_kind, risk }) => ({ requester, kinds, no_kind, risk })),
  };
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
  const [previewRevision, setPreview] = useState<string | null>(null);
  const preview = rules.length === 0 && template && fingerprint ? previewRevision : null;
  const [search] = useSearchParams();
  const [draft, setDraft] = useState<{
    mode: "add" | "edit" | "delete";
    rule: DraftRule;
    revision: string;
  } | null>(null);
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
  const remaining = Math.max(
    0,
    (limits?.ordinary ?? 20) - rules.filter((rule) => rule.key !== limits?.confirmation_key).length,
  );
  const kindsLink = new URLSearchParams(search);
  kindsLink.set("tab", "rules");
  kindsLink.set("rules_section", "kinds");

  function open(mode: "add" | "edit" | "delete", rule: ApprovalRule) {
    if (!fingerprint) return;
    save.reset();
    setDraft({ mode, rule: editable(rule), revision: fingerprint });
  }

  if (draft && fingerprint) {
    const { mode, rule, revision } = draft;
    const stale = revision !== fingerprint;
    const deleting = mode === "delete";
    const duplicate =
      !deleting &&
      rules.some(
        (item) =>
          item.key !== rule.key &&
          item.name.trim().toLowerCase() === rule.name.trim().toLowerCase(),
      );
    function submit() {
      const next = savedRule(rule);
      const approvals =
        mode === "add"
          ? [...rules, next]
          : mode === "delete"
            ? rules.filter((item) => item.key !== rule.key)
            : rules.map((item) => (item.key === rule.key ? next : item));
      save.mutate({ next: { ...work, approvals }, revision });
    }
    return (
      <fieldset disabled={save.isPending} className="min-w-0 space-y-5">
        {deleting ? (
          <div className="space-y-1">
            <h4 className="font-medium break-words">Delete “{rule.name}”?</h4>
            <p className="text-muted-foreground">
              Tickets will stop requesting this approval. Past decisions stay in ticket history.
            </p>
          </div>
        ) : (
          <ApprovalForm
            rule={rule}
            work={work}
            adding={mode === "add"}
            update={(fields) => {
              if (save.isError) save.reset();
              setDraft({ ...draft, rule: { ...rule, ...fields } });
            }}
          />
        )}
        {duplicate && <p role="alert">Choose a different approval name. This one is in use.</p>}
        {stale ? (
          <p role="alert">Settings changed. Cancel and reopen to see the latest rules.</p>
        ) : (
          save.isError && (
            <p role="alert" className="text-destructive">
              {writeErrorMessage(save.error)}
            </p>
          )
        )}
        <div className="flex justify-end gap-2 border-t pt-4">
          <Button size="sm" variant="outline" onClick={() => setDraft(null)}>
            Cancel
          </Button>
          <Button
            size="sm"
            variant={deleting ? "destructive" : "default"}
            disabled={stale || duplicate || (!deleting && !rule.name.trim())}
            onClick={submit}
          >
            {deleting ? "Delete approval" : "Save"}
          </Button>
        </div>
      </fieldset>
    );
  }

  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="min-w-48 flex-1 text-muted-foreground">
          Choose which tickets need review and when agents should ask. Pending approvals never block
          Done.
        </p>
        {template && fingerprint && rules.length === 0 && (
          <Button
            variant="outline"
            size="sm"
            aria-expanded={!!preview}
            onClick={() => {
              save.reset();
              setPreview(preview ? null : fingerprint);
            }}
            disabled={save.isPending}
          >
            {preview ? "Close preview" : "Preview software development template"}
          </Button>
        )}
        {fingerprint && !preview && (
          <Button
            size="sm"
            disabled={remaining <= 0 || save.isPending}
            onClick={() =>
              open("add", { key: "", name: "", enabled: true, required: false, when: [any] })
            }
          >
            Add approval
          </Button>
        )}
      </div>
      {rules.length === 0 && !preview && <p>No approvals configured.</p>}
      {rules.map((rule) => (
        <div
          key={rule.key}
          className="flex flex-wrap items-start justify-between gap-3 border-t pt-4"
        >
          <div className="min-w-0 flex-1 space-y-1 break-words">
            <p className="font-medium">{rule.name}</p>
            <p>{rule.when.map((condition) => describe(condition, work)).join(" or ")}</p>
            <p className="text-muted-foreground">
              {!rule.enabled && "Paused · "}
              {timing[action(rule)]} · {signer(rule.key)}
            </p>
          </div>
          {fingerprint && (
            <div className="flex gap-1">
              <Button
                size="sm"
                variant="outline"
                aria-label={`Edit ${rule.name}`}
                onClick={() => open("edit", rule)}
              >
                Edit
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="text-destructive"
                aria-label={`Delete ${rule.name}`}
                onClick={() => open("delete", rule)}
              >
                Delete
              </Button>
            </div>
          )}
        </div>
      ))}
      {fingerprint && !remaining && !preview && (
        <p className="text-muted-foreground">Approval limit reached.</p>
      )}
      {!work.kinds.length && fingerprint && !preview && (
        <Link className="block underline" to={`?${kindsLink}`}>
          Create a ticket kind
        </Link>
      )}
      {preview && template && (
        <div className="space-y-3 border-t pt-3">
          {preview !== fingerprint && (
            <p role="alert">Settings changed. Close and reopen the preview to review additions.</p>
          )}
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
        </div>
      )}
    </>
  );
}

function ApprovalForm({
  rule,
  work,
  adding,
  update,
}: {
  rule: DraftRule;
  work: FactoryWorkRules;
  adding: boolean;
  update: (fields: Partial<DraftRule>) => void;
}) {
  return (
    <>
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-3">
          <h4 className="font-medium">{adding ? "New approval" : "Edit approval"}</h4>
          {!adding && (
            <label className="flex items-center gap-2">
              <Switch
                size="sm"
                checked={rule.enabled}
                onCheckedChange={(enabled) => update({ enabled })}
              />
              Enabled
            </label>
          )}
        </div>
        <label className="grid gap-1.5">
          Approval name
          <Input
            autoFocus
            value={rule.name}
            maxLength={80}
            placeholder="e.g. Publishing review"
            onChange={(event) => update({ name: event.target.value })}
          />
        </label>
      </div>
      <div className="space-y-3 border-t pt-4">
        <div className="space-y-1">
          <h4 className="font-medium">Conditions</h4>
          <p className="text-muted-foreground">
            {rule.when.length > 1
              ? "A ticket matches if it meets all the conditions in any one group."
              : "All filters below must match. Add a group to match other tickets too."}
          </p>
        </div>
        {rule.when.map((condition, position) => {
          function edit(fields: Partial<ApprovalCondition>) {
            update({
              when: rule.when.map((item, i) => (i === position ? { ...item, ...fields } : item)),
            });
          }
          return (
            <div key={condition.rowId} className="space-y-2">
              {position > 0 && <div className="text-xs font-medium text-muted-foreground">OR</div>}
              <div className="flex flex-wrap items-end gap-3 rounded-lg bg-muted/40 p-3">
                <div className="min-w-0">
                  <p className="px-2 text-xs text-muted-foreground">Ticket kinds</p>
                  <KindSelector work={work} condition={condition} edit={edit} />
                </div>
                <div>
                  <p className="px-2 text-xs text-muted-foreground">Requester</p>
                  <FactoryRuleMenu
                    label="Requester"
                    value={condition.requester}
                    options={requesters}
                    onChange={(value) =>
                      edit({ requester: value as ApprovalCondition["requester"] })
                    }
                  />
                </div>
                <div>
                  <p className="px-2 text-xs text-muted-foreground">Risk label</p>
                  <FactoryRuleMenu
                    label="Risk label"
                    value={String(condition.risk)}
                    options={{ null: "Any risk", true: "With risk", false: "Without risk" }}
                    onChange={(value) => edit({ risk: value === "null" ? null : value === "true" })}
                  />
                </div>
                {rule.when.length > 1 && (
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Remove group ${position + 1}`}
                    onClick={() => update({ when: rule.when.filter((_, i) => i !== position) })}
                  >
                    Remove group
                  </Button>
                )}
              </div>
            </div>
          );
        })}
        {rule.when.length < 8 && (
          <Button
            variant="link"
            size="sm"
            className="h-auto px-0"
            onClick={() =>
              update({
                when: [...rule.when, { ...rule.when[rule.when.length - 1], rowId: randomUUID() }],
              })
            }
          >
            Add another group (OR)
          </Button>
        )}
      </div>
      <div className="space-y-2 border-t pt-4">
        <h4 className="font-medium">Rule</h4>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-muted-foreground">Action</span>
          <FactoryRuleMenu
            label="Action"
            value={action(rule)}
            options={timing}
            onChange={(value) =>
              update({
                required: value !== "info",
                ask_at: value === "start" ? "start" : "completion",
              })
            }
          />
        </div>
        <p className="text-muted-foreground">
          {!rule.enabled
            ? "This approval is paused."
            : rule.required
              ? "Agents ask for a decision, but tickets can still move to Done."
              : "Matching tickets show this approval without asking for a decision."}
        </p>
        <p className="text-muted-foreground">
          <span className="font-medium text-foreground">Approver</span> · {signer(rule.key)}
        </p>
      </div>
    </>
  );
}
