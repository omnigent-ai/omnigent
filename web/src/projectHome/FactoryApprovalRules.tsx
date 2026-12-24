import { PlusIcon, XIcon } from "lucide-react";
import {
  FactoryApprovalConditions,
  SavedConditions,
  allTickets,
  describe,
  type ConditionGroup,
} from "./FactoryApprovalConditions";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
  DropdownMenuCheckboxItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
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
  approverRoles,
  approverNames,
  type ApprovalRule,
  type FactoryWorkRules,
  type FactorySettings,
  type FactoryStage,
} from "@/lib/factoryApi";

type DraftRule = Omit<ApprovalRule, "when"> & { when: ConditionGroup[] };

function editable(rule: ApprovalRule): DraftRule {
  return {
    ...rule,
    when: rule.when.map((item) => ({ ...item, rowId: randomUUID() })),
  };
}

function signer({ id, approvers }: Pick<ApprovalRule, "id" | "approvers">) {
  if (approvers && !approvers.members.length && !approvers.roles.length) return "";
  if (approvers)
    return (
      describeApprovers(approvers) +
      (id === "approved" || id === "owner-ok" ? " · exact commit" : "")
    );
  if (id === "approved") return "Owner or reviewer · exact commit";
  if (id === "owner-ok") return "Owner · exact commit";
  if (id === "product-ok" || id === "risk-ok") return "Owner or Manager";
  return "Project owner";
}

const timing = {
  start: "Ask before starting",
  completion: "Ask before completing",
};

function timingLabel(rule: ApprovalRule) {
  return timing[rule.ask_at ?? "completion"];
}

function savedRule({ when, ...rule }: DraftRule, previous?: ApprovalRule): ApprovalRule {
  const clearingLabels =
    previous?.when.some((item) => item.labels?.length) && !when.some((item) => item.labels?.length);
  return {
    ...rule,
    name: rule.name.trim(),
    when: when.map(({ requester, kinds, no_kind, risk, labels, stages }, index) => ({
      requester,
      stages,
      kinds,
      no_kind,
      risk,
      labels: clearingLabels && index === 0 ? [] : labels,
    })),
  };
}

function SoftwareTemplate({
  stages,
  work,
  template,
  apply,
  cancel,
  remaining,
  busy,
}: {
  stages: FactoryStage[];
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
  const selected = rules.filter((rule) => !conflict(rule) && !excluded.includes(rule.id));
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
          <label key={rule.id} className="flex items-start gap-3 p-3">
            <Checkbox
              className="mt-0.5"
              aria-label={rule.name}
              disabled={!!conflict(rule)}
              checked={selected.includes(rule)}
              onCheckedChange={() => toggle(rule.id)}
            />
            <span className="min-w-0 space-y-1 break-words">
              <span className="block font-medium">{rule.name}</span>
              <span className="block">
                <span className="text-muted-foreground">Conditions · </span>
                {rule.when
                  .map((condition) => describe(condition, { ...template, kinds: resolved }, stages))
                  .join(" OR ")}
              </span>
              <span className="block">
                <span className="text-muted-foreground">Rule · </span>
                {timingLabel(rule)} · {signer(rule)}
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

function SavedApprovers({ rule }: { rule: ApprovalRule }) {
  const [open, setOpen] = useState(false);
  if (!rule.approvers) return <span>{signer(rule)}</span>;
  const names = approverNames(rule.approvers);
  const remaining = names.length - 2;
  const chip = "max-w-full break-all rounded-md border bg-muted/40 px-2 py-0.5";
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
      {names.slice(0, 2).map((name) => (
        <span key={name} className={chip}>
          {name}
        </span>
      ))}
      {remaining > 0 && (
        <HoverCard open={open} onOpenChange={setOpen} openDelay={150} closeDelay={150}>
          <HoverCardTrigger asChild>
            <button
              type="button"
              aria-expanded={open}
              onClick={() => setOpen(true)}
              onPointerUp={(event) => {
                if (event.pointerType === "touch") setOpen(true);
              }}
              className={chip + " hover:bg-muted"}
            >
              +{remaining} {remaining === 1 ? "approver" : "approvers"}
              <span className="sr-only">. All approvers: {names.join(", ")}</span>
            </button>
          </HoverCardTrigger>
          <HoverCardContent className="max-h-[min(20rem,var(--radix-hover-card-content-available-height))] overflow-auto">
            <p className="border-b pb-2 font-medium">All approvers ({names.length})</p>
            <ul className="space-y-1.5 pt-2">
              {names.map((name) => (
                <li key={name} className="break-all">
                  {name}
                </li>
              ))}
            </ul>
          </HoverCardContent>
        </HoverCard>
      )}
      {(rule.id === "approved" || rule.id === "owner-ok") && (
        <span className="text-muted-foreground">Exact commit</span>
      )}
    </div>
  );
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
    roles: rule.id === "product-ok" || rule.id === "risk-ok" ? ["owner", "manager"] : ["owner"],
    members: [],
  };
  if (!people.supported) return <p>{signer(rule)} · Approval delegation is unavailable.</p>;
  const options = [...new Set([...members, ...people.members])];
  const selected = [
    ...roles.map((role) => ({
      name: approverRoles[role],
      remove: () => change({ roles: roles.filter((item) => item !== role), members }),
    })),
    ...members.map((id) => ({
      name: "@" + id,
      remove: () => change({ roles, members: members.filter((item) => item !== id) }),
    })),
  ];
  return (
    <div className="flex min-w-0 flex-1 flex-wrap items-start gap-2">
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
        {rule.approvers ? (
          selected.map(({ name, remove }) => (
            <button
              key={name}
              type="button"
              aria-label={`Remove ${name}`}
              onClick={remove}
              className="inline-flex max-w-full items-center gap-1.5 rounded-md border bg-muted/40 px-2 py-1.5 hover:bg-muted"
            >
              <span className="break-all">{name}</span>
              <XIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
            </button>
          ))
        ) : (
          <span className="leading-8">{signer(rule)}</span>
        )}
      </div>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="ghost" size="sm" type="button" aria-label="Add approver">
            <PlusIcon aria-hidden /> Add
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="min-w-56 max-h-80 overflow-y-auto">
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
              {approverRoles[role]}
            </DropdownMenuCheckboxItem>
          ))}
          <DropdownMenuSeparator />
          {options.map((id) => (
            <DropdownMenuCheckboxItem
              key={`member-${id}`}
              disabled={members.length >= 20 && !members.includes(id)}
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
        <p className="basis-full" role="alert">
          Select at least one approver.
        </p>
      )}
      {rule.id === "approved" && (
        <p className="basis-full text-muted-foreground">
          Selecting people or roles replaces reviewer agents for this rule.
        </p>
      )}
    </div>
  );
}

export function FactoryApprovalRules({
  people,
  projectId,
  stages,
  labelFilters,
  work,
  template,
  limits,
  rules,
  fingerprint,
}: {
  projectId: string;
  stages: FactoryStage[];
  labelFilters: boolean;
  work: FactoryWorkRules;
  template?: FactoryWorkRules;
  people: People;
  limits?: FactorySettings["approval_limits"];
  rules: ApprovalRule[];
  fingerprint?: string;
}) {
  const client = useQueryClient();
  const canEdit = work.format !== 2 && !!fingerprint;
  const [previewRevision, setPreview] = useState<string | null>(null);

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
    (limits?.ordinary ?? 20) - rules.filter((rule) => rule.id !== limits?.confirmation_id).length,
  );

  function open(mode: "add" | "edit" | "delete", rule: ApprovalRule) {
    if (!canEdit || !fingerprint) return;
    save.reset();
    setDraft({ mode, rule: editable(rule), revision: fingerprint });
  }

  if (canEdit && draft && fingerprint) {
    const { mode, rule, revision } = draft;
    const stale =
      revision !== fingerprint ||
      (!labelFilters &&
        [rule, ...rules].some((item) => item.when.some((group) => group.labels?.length)));
    const deleting = mode === "delete";
    const duplicate =
      !deleting &&
      rules.some(
        (item) =>
          item.id !== rule.id && item.name.trim().toLowerCase() === rule.name.trim().toLowerCase(),
      );
    function submit() {
      const next = savedRule(
        rule,
        rules.find((item) => item.id === rule.id),
      );
      const approvals =
        mode === "add"
          ? [...rules, next]
          : mode === "delete"
            ? rules.filter((item) => item.id !== rule.id)
            : rules.map((item) => (item.id === rule.id ? next : item));
      save.mutate({ next: { ...work, approvals }, revision });
    }
    return (
      <fieldset disabled={save.isPending} className="min-w-0 space-y-3">
        {deleting ? (
          <div className="space-y-1">
            <h4 className="font-medium break-words">Delete “{rule.name}”?</h4>
            <p className="text-muted-foreground">
              Tickets will stop requesting this approval. Past decisions stay in ticket history.
            </p>
          </div>
        ) : (
          <ApprovalForm
            projectId={projectId}
            stages={stages}
            labelFilters={labelFilters}
            people={people}
            rule={rule}
            work={work}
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
            {deleting ? "Delete approval" : "Save"}
          </Button>
        </div>
      </fieldset>
    );
  }

  if (canEdit && previewRevision && template && fingerprint && rules.length === 0) {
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
          stages={stages}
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
      {work.format === 2 && (
        <p>This server runs an older version. Update it to edit approvals here.</p>
      )}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="min-w-48 flex-1 text-muted-foreground">
          Choose which tickets need review and when agents should ask. Pending approvals never block
          Done.
        </p>
        {canEdit && template && fingerprint && rules.length === 0 && (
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
        {canEdit && (
          <Button
            size="sm"
            disabled={remaining <= 0 || save.isPending}
            onClick={() =>
              open("add", {
                id: "",
                ...(people.supported
                  ? { approvers: { roles: ["owner" as const], members: [] } }
                  : {}),
                name: "",
                ask_at: "completion",
                when: [allTickets],
              })
            }
          >
            Add approval
          </Button>
        )}
      </div>
      {rules.length === 0 && <p>No approvals configured.</p>}
      {rules.map((rule) => (
        <div key={rule.id} className="rounded-xl border px-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-2">
            <h4 className="min-w-0 break-words text-base font-semibold">{rule.name}</h4>
            {canEdit && (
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
          <dl className="mt-3 grid grid-cols-[auto_minmax(0,1fr)] items-baseline gap-x-5 gap-y-3">
            <dt className="font-medium">Conditions</dt>
            <dd>
              <SavedConditions rule={rule} work={work} stages={stages} />
            </dd>
            <dt className="font-medium">Rule</dt>
            <dd>
              {work.format === 2 && rule.enabled === false && "Paused · "}
              {work.format === 2 && rule.required === false ? "Optional" : timingLabel(rule)}
            </dd>
            <dt className="font-medium">Approvers</dt>
            <dd>
              <SavedApprovers rule={rule} />
            </dd>
          </dl>
        </div>
      ))}
      {canEdit && !remaining && <p className="text-muted-foreground">Approval limit reached.</p>}
    </>
  );
}

function ApprovalForm({
  projectId,
  stages,
  labelFilters,
  people,
  rule,
  work,
  update,
}: {
  rule: DraftRule;
  projectId: string;
  stages: FactoryStage[];
  labelFilters: boolean;
  work: FactoryWorkRules;
  people: People;
  update: (fields: Partial<DraftRule>) => void;
}) {
  return (
    <>
      <Input
        autoFocus
        aria-label="Approval name"
        className="h-auto border-0 bg-transparent px-1 text-base font-semibold shadow-none md:text-base"
        value={rule.name}
        maxLength={80}
        placeholder="Approval name"
        onChange={(event) => update({ name: event.target.value })}
      />
      <div className="grid grid-cols-[auto_minmax(0,1fr)] items-center gap-x-3 rounded-lg border bg-muted/30 px-3 py-2">
        <h4 className="font-medium">Conditions</h4>
        <FactoryApprovalConditions
          groups={rule.when}
          labelFilters={labelFilters}
          projectId={projectId}
          stages={stages}
          work={work}
          change={(when) => update({ when })}
        />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-x-3 rounded-lg border bg-muted/30 px-3 py-2">
        <h4 className="font-medium">Rule</h4>
        <FactoryRuleMenu
          label="Rule"
          value={rule.ask_at ?? "completion"}
          options={timing}
          onChange={(value) =>
            update({
              ask_at: value === "start" ? "start" : "completion",
            })
          }
        />
      </div>
      <div className="flex flex-wrap items-start gap-3 rounded-lg border bg-muted/30 px-3 py-2">
        <h4 className="font-medium leading-8">Approvers</h4>
        <ApproverSelector
          people={people}
          rule={rule}
          change={(approvers) => update({ approvers })}
        />
      </div>
    </>
  );
}
