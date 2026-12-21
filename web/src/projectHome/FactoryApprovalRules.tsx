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
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  factoryKeys,
  updateWorkRules,
  writeErrorMessage,
  type Approvers,
  describeApprovers,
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

function signer({ key, approvers }: Pick<ApprovalRule, "key" | "approvers">) {
  if (approvers && !approvers.members.length && !approvers.roles.length) return "";
  if (approvers)
    return (
      describeApprovers(approvers) +
      (key === "approved" || key === "owner-ok" ? " · exact commit" : "")
    );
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
    enabled: true,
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
  cancel,
  remaining,
  busy,
}: {
  work: FactoryWorkRules;
  template: FactoryWorkRules;
  apply: (next: FactoryWorkRules) => void;
  cancel: () => void;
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
  const conflicts = new Map<string, string>();
  const resolved = template.kinds.map((kind) => {
    const sameId = work.kinds.find((item) => item.id === kind.id);
    if (sameId) return sameId;
    const matches = work.kinds.filter(
      (item) => item.name.trim().toLowerCase() === kind.name.toLowerCase(),
    );
    if (matches.length === 1 && !templateIds.has(matches[0].id)) return matches[0];
    if (matches.length) conflicts.set(kind.id, kind.name);
    return kind;
  });
  const ids = new Map(template.kinds.map((kind, index) => [kind.id, resolved[index].id]));
  const rules = (template.approvals ?? []).map((rule) => ({
    ...rule,
    when: rule.when.map((condition) => ({
      ...condition,
      kinds: condition.kinds.map((id) => ids.get(id) ?? id),
    })),
  }));
  const kindIds = (rule: ApprovalRule) => rule.when.flatMap((item) => item.kinds);
  const conflict = (rule: ApprovalRule) =>
    kindIds(rule)
      .map((id) => conflicts.get(id))
      .find(Boolean);
  const selected = rules.filter((rule) => !conflict(rule) && !excluded.includes(rule.key));
  const needed = new Set(selected.flatMap(kindIds));
  const additions = resolved.filter((kind) => needed.has(kind.id) && !work.kinds.includes(kind));
  return (
    <fieldset className="min-w-0 space-y-4" disabled={busy}>
      <div className="space-y-1">
        <h4 className="font-medium">Software development approvals</h4>
        <p className="text-muted-foreground">
          Select the approvals to add. Tickets can still move to Done while approval is pending.
        </p>
      </div>
      <div className="divide-y rounded-lg border">
        {rules.map((rule) => (
          <label key={rule.key} className="flex items-start gap-3 p-3">
            <Checkbox
              className="mt-0.5"
              aria-label={rule.name}
              disabled={!!conflict(rule)}
              checked={selected.includes(rule)}
              onCheckedChange={() => toggle(rule.key)}
            />
            <span className="min-w-0 space-y-1 break-words">
              <span className="block font-medium">{rule.name}</span>
              <span className="block">
                <span className="text-muted-foreground">Conditions · </span>
                {rule.when
                  .map((condition) => describe(condition, { ...template, kinds: resolved }))
                  .join(" or ")}
              </span>
              <span className="block">
                <span className="text-muted-foreground">Rule · </span>
                {timing[action(rule)]} · {signer(rule)}
              </span>
              {conflict(rule) && (
                <span className="block text-destructive">
                  Rename the conflicting ticket kind “{conflict(rule)}” to include this approval.
                </span>
              )}
            </span>
          </label>
        ))}
      </div>
      {!!additions.length && (
        <p role="status" className="break-words">
          <span className="font-medium">Ticket kinds to create</span> ·{" "}
          {additions.map((kind) => kind.name).join(", ")}
        </p>
      )}
      {selected.length > remaining && <p role="alert">Select at most {remaining} approvals.</p>}
      <div className="flex justify-end gap-2">
        <Button size="sm" variant="outline" onClick={cancel}>
          Cancel
        </Button>
        <Button
          size="sm"
          disabled={selected.length > remaining || !selected.length}
          onClick={() =>
            apply({ ...work, kinds: [...work.kinds, ...additions], approvals: selected })
          }
        >
          Apply template
        </Button>
      </div>
    </fieldset>
  );
}

interface People {
  supported: boolean;
  members: string[];
  unavailable: boolean;
  loading: boolean;
  loadMore?: () => void;
}

function ApproverSelector({
  rule,
  people,
  change,
}: {
  rule: DraftRule;
  people: People;
  change: (value: Approvers) => void;
}) {
  const { roles, members }: Approvers = rule.approvers ?? {
    roles: rule.key === "product-ok" || rule.key === "risk-ok" ? ["owner", "manager"] : ["owner"],
    members: [],
  };
  const labels = { owner: "Project owner", manager: "Managers", editor: "Editors" };
  if (!people.supported)
    return <p>Approvers · {signer(rule)}. Approval delegation is unavailable.</p>;
  const options = [...new Set([...members, ...people.members])];
  return (
    <div className="space-y-1.5">
      <div className="font-medium">Approvers</div>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <ComposerHarnessTrigger
            label="Approvers"
            model={signer(rule) || "Select approvers"}
            className="min-h-9 gap-1.5 text-foreground md:min-h-9"
          />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" className="min-w-56 max-h-80 overflow-y-auto">
          {(["owner", "manager", "editor"] as const).map((role) => (
            <DropdownMenuCheckboxItem
              key={role}
              checked={roles.includes(role)}
              onSelect={(event) => event.preventDefault()}
              onCheckedChange={(checked) =>
                change({
                  roles: checked ? [...roles, role] : roles.filter((entry) => entry !== role),
                  members,
                })
              }
            >
              {labels[role]}
            </DropdownMenuCheckboxItem>
          ))}
          <DropdownMenuSeparator />
          {options.map((id) => (
            <DropdownMenuCheckboxItem
              key={id}
              checked={members.includes(id)}
              onSelect={(event) => event.preventDefault()}
              onCheckedChange={(checked) =>
                change({
                  roles,
                  members: checked ? [...members, id] : members.filter((entry) => entry !== id),
                })
              }
            >
              @{id}
            </DropdownMenuCheckboxItem>
          ))}
          {people.loadMore && (
            <Button variant="ghost" size="sm" onClick={people.loadMore}>
              Load more people
            </Button>
          )}
          {(people.loading || people.unavailable || !options.length) && (
            <p className="p-2 text-xs text-muted-foreground">
              {people.unavailable
                ? "Member list unavailable"
                : people.loading
                  ? "Loading members…"
                  : "No Editors or Managers"}
            </p>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      {rule.approvers && !roles.length && !members.length && (
        <p role="alert">Select at least one approver.</p>
      )}
      <p className="text-muted-foreground">
        Any one selection can approve. Roles are separate. Named members need Editor or Manager
        access.
      </p>
      {rule.key === "approved" && (
        <p className="text-muted-foreground">
          Selecting people or roles replaces reviewer agents for this rule.
        </p>
      )}
      {rule.approvers && (
        <p className="text-muted-foreground">
          Changing conditions, action or approvers resets this rule’s approvals. Changes to project
          membership reset all configured approvals.
        </p>
      )}
    </div>
  );
}

export function FactoryApprovalRules({
  people,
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
  people: People;
  limits?: FactorySettings["approval_limits"];
  rules: ApprovalRule[];
  fingerprint?: string;
}) {
  const client = useQueryClient();
  const [previewRevision, setPreview] = useState<string | null>(null);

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
            people={people}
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
            disabled={
              stale ||
              duplicate ||
              (!deleting &&
                (!rule.name.trim() || (rule.approvers && !describeApprovers(rule.approvers))))
            }
            onClick={submit}
          >
            {deleting ? "Delete approval" : rule.enabled ? "Save" : "Save and activate"}
          </Button>
        </div>
      </fieldset>
    );
  }

  if (previewRevision && template && fingerprint && rules.length === 0) {
    const cancel = () => setPreview(null);
    if (previewRevision !== fingerprint) {
      return (
        <>
          <p role="alert">Settings changed. Cancel and reopen the preview to review additions.</p>
          <Button size="sm" variant="outline" onClick={cancel}>
            Cancel
          </Button>
        </>
      );
    }
    return (
      <>
        <SoftwareTemplate
          work={work}
          template={template}
          remaining={remaining}
          busy={save.isPending}
          cancel={cancel}
          apply={(next) => save.mutate({ next, revision: previewRevision })}
        />
        {save.isError && <p role="alert">{writeErrorMessage(save.error)}</p>}
      </>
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
            onClick={() => {
              save.reset();
              setPreview(fingerprint);
            }}
            disabled={save.isPending}
          >
            Preview software development template
          </Button>
        )}
        {fingerprint && (
          <Button
            size="sm"
            disabled={remaining <= 0 || save.isPending}
            onClick={() =>
              open("add", {
                key: "",
                ...(people.supported
                  ? { approvers: { roles: ["owner" as const], members: [] } }
                  : {}),
                name: "",
                enabled: true,
                required: false,
                when: [any],
              })
            }
          >
            Add approval
          </Button>
        )}
      </div>
      {rules.length === 0 && <p>No approvals configured.</p>}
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
              {timing[action(rule)]} · {signer(rule)}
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
      {fingerprint && !remaining && (
        <p className="text-muted-foreground">Approval limit reached.</p>
      )}
      {!work.kinds.length && fingerprint && (
        <Link className="block underline" to={`?${kindsLink}`}>
          Create a ticket kind
        </Link>
      )}
    </>
  );
}

function ApprovalForm({
  people,
  rule,
  work,
  adding,
  update,
}: {
  rule: DraftRule;
  work: FactoryWorkRules;
  people: People;
  adding: boolean;
  update: (fields: Partial<DraftRule>) => void;
}) {
  return (
    <>
      <div className="space-y-3">
        <h4 className="font-medium">{adding ? "New approval" : "Edit approval"}</h4>
        {!rule.enabled && (
          <p className="text-muted-foreground">This approval is paused. Saving will activate it.</p>
        )}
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
          {rule.required
            ? "Agents ask for a decision, but tickets can still move to Done."
            : "Matching tickets show this approval without asking for a decision."}
        </p>
        <ApproverSelector
          people={people}
          rule={rule}
          change={(approvers) => update({ approvers })}
        />
      </div>
    </>
  );
}
