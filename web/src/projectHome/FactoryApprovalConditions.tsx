import { useState } from "react";
import { CheckIcon, ChevronRightIcon, PlusIcon, XIcon } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  listProjectTickets,
  type ApprovalCondition,
  type ApprovalRule,
  type ApprovalLabelFilter,
  type FactoryWorkRules,
  type FactoryStage,
} from "@/lib/factoryApi";
import { randomUUID } from "@/lib/randomUUID";
import { FactoryRuleMenu } from "./FactoryRuleMenu";

// These labels can change outside ticket edits, including automatic wait expiry.
const reserved = new Set([
  "needs-human",
  "waiting",
  "approved",
  "owner-ok",
  "risk-ok",
  "product-ok",
  "push-ok",
]);

const requesters = {
  owner: "Requested by project owner",
  non_owner: "Requested by someone else",
  external: "External requester",
} as const;

export const allTickets: ApprovalCondition = { kinds: [], risk: null, requester: "any" };
export type ConditionGroup = ApprovalCondition & { rowId: string };

function labelsOf(group: ApprovalCondition): ApprovalLabelFilter[] {
  const labels = group.labels ?? [];
  return group.risk == null ? labels : [{ key: "risk", exclude: !group.risk }, ...labels];
}

function parts(group: ApprovalCondition, work: FactoryWorkRules, stages: FactoryStage[] = []) {
  const kinds = group.kinds.map((id) => work.kinds.find((kind) => kind.id === id)?.name ?? id);
  const fields: { id: string; name: string; value: string; summary?: string }[] = [];
  if (group.stages?.length) {
    fields.push({
      id: "stage",
      name: "Stage",
      summary:
        "Stage " +
        group.stages.map((id) => stages.find((stage) => stage.id === id)?.name ?? id).join(", "),
      value: group.stages
        .map((id) => stages.find((stage) => stage.id === id)?.name ?? id)
        .join(", "),
    });
  }
  if (group.no_kind || kinds.length) {
    fields.push({
      id: "kind",
      name: "Ticket kind",
      value: group.no_kind ? "No kind" : kinds.join(", "),
    });
  }
  if (group.requester !== "any") {
    fields.push({
      id: "requester",
      name: "Requester",
      summary: requesters[group.requester],
      value: { owner: "Project owner", non_owner: "Someone else", external: "External requester" }[
        group.requester
      ],
    });
  }
  for (const { key, value, exclude } of labelsOf(group)) {
    const label = value == null ? key : key + " = " + value;
    fields.push({
      id: "label-" + key,
      name: exclude ? "Exclude label" : "Label",
      summary: (exclude ? "Excludes " : value == null ? "Label " : "") + label,
      value: label,
    });
  }
  return fields;
}

export function describe(
  group: ApprovalCondition,
  work: FactoryWorkRules,
  stages: FactoryStage[] = [],
) {
  return (
    parts(group, work, stages)
      .map(({ name, value }) => name + (name === "Stage" ? " " : ": ") + value)
      .join(" AND ") || "All tickets"
  );
}

export function SavedConditions({
  rule,
  work,
  stages,
}: {
  rule: ApprovalRule;
  work: FactoryWorkRules;
  stages: FactoryStage[];
}) {
  return (
    <div className="min-w-0 space-y-1.5">
      {rule.when.map((group, index) => {
        const fields = parts(group, work, stages);
        return (
          <div key={JSON.stringify([group, index])} className="flex items-baseline gap-2">
            {index > 0 && (
              <span className="rounded bg-muted px-1.5 py-0.5 text-xs font-semibold text-muted-foreground">
                OR
              </span>
            )}
            <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
              {!fields.length && "All tickets"}
              {fields.map(({ id, summary, value }, i) => (
                <span key={id} className="inline-flex min-w-0 items-baseline gap-2">
                  {i > 0 && <span className="text-xs font-medium text-muted-foreground">AND</span>}
                  <span className="min-w-0 break-words">{summary ?? value}</span>
                </span>
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function LabelOptions({
  projectId,
  labels,
  change,
}: {
  projectId: string;
  labels: ApprovalLabelFilter[];
  change: (labels: ApprovalLabelFilter[]) => void;
}) {
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [exclude, setExclude] = useState(false);
  const key = name.trim();
  const recent = useQuery({
    queryKey: ["factory", projectId, "approval-labels"],
    queryFn: async ({ signal }) => {
      const page = await listProjectTickets(projectId, { limit: 30 }, signal);
      return [
        ...new Set(page.data.flatMap((ticket) => ticket.labels.map((item) => item.key))),
      ].sort();
    },
    staleTime: 60000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const choices = recent.data ?? [];
  const used = new Set(labels.map((item) => item.key));
  return (
    <>
      {labels.map((label, index) => (
        <Button
          key={label.key}
          variant="ghost"
          size="sm"
          className="h-auto w-full justify-between whitespace-normal break-all"
          onClick={() => change(labels.filter((_, i) => i !== index))}
        >
          {label.exclude ? "Exclude" : "Include"} {label.key}
          {label.value != null && " = " + label.value}
          <XIcon aria-hidden />
        </Button>
      ))}
      <FactoryRuleMenu
        label="Label operator"
        value={exclude ? "exclude" : "include"}
        options={{ include: "Include", exclude: "Do not include" }}
        onChange={(option) => setExclude(option === "exclude")}
      />
      <Input
        aria-label="Label name"
        placeholder="Find or enter a label"
        maxLength={64}
        value={name}
        onChange={(event) => setName(event.target.value)}
      />
      {reserved.has(key) && <p className="text-xs">This label is managed by the system.</p>}
      <div className="max-h-32 overflow-y-auto">
        {choices
          .filter(
            (item) =>
              !reserved.has(item) &&
              !used.has(item) &&
              item !== key &&
              item.toLowerCase().includes(key.toLowerCase()),
          )
          .map((item) => (
            <Button
              key={item}
              size="sm"
              variant="ghost"
              className="w-full justify-start"
              onClick={() => setName(item)}
            >
              <span className="truncate">{item}</span>
            </Button>
          ))}
      </div>
      <Input
        aria-label="Exact value"
        placeholder="Exact value (optional)"
        maxLength={256}
        value={value}
        onChange={(event) => setValue(event.target.value)}
      />
      <Button
        size="sm"
        disabled={!key || reserved.has(key) || used.has(key) || labels.length >= 20}
        onClick={() => {
          change([...labels, { key, exclude, value: value || null }]);
          setName("");
          setValue("");
        }}
      >
        Add label
      </Button>
    </>
  );
}

function GroupMenu({
  group,
  work,
  projectId,
  stages,
  labelFilters,
  edit,
}: {
  group: ApprovalCondition;
  work: FactoryWorkRules;
  projectId: string;
  stages: FactoryStage[];
  labelFilters: boolean;
  edit: (fields: Partial<ApprovalCondition>) => void;
}) {
  const [attribute, setAttribute] = useState("Ticket kind");
  const choices = [{ id: "", name: "No kind" }, ...work.kinds];
  return (
    <div className="flex flex-wrap gap-2">
      <div className="min-w-32 flex-1">
        {[
          "Ticket kind",
          // Deprecated format-2 editor support; remove in 0.30.0.
          ...(work.format === 2 ? [] : ["Stage"]),
          "Requester",
          labelFilters ? "Labels" : "Risk",
        ].map((name) => (
          <Button
            key={name}
            size="sm"
            variant={attribute === name ? "secondary" : "ghost"}
            className="w-full justify-between"
            aria-pressed={attribute === name}
            onClick={() => setAttribute(name)}
          >
            {name}
            <ChevronRightIcon aria-hidden />
          </Button>
        ))}
      </div>
      <div className="min-w-0 grow basis-52 space-y-1">
        {attribute === "Ticket kind" &&
          choices.map(({ id, name }) => {
            const checked = id ? group.kinds.includes(id) : !!group.no_kind;
            return (
              <Button
                key={id}
                size="sm"
                variant="ghost"
                className="w-full justify-between"
                aria-pressed={checked}
                onClick={() =>
                  edit({
                    kinds: !id
                      ? []
                      : checked
                        ? group.kinds.filter((item) => item !== id)
                        : [...group.kinds, id],
                    no_kind: !id && !checked,
                  })
                }
              >
                <span className="truncate">{name}</span>
                {checked && <CheckIcon aria-hidden />}
              </Button>
            );
          })}
        {attribute === "Stage" &&
          stages
            .filter((stage) => !stage.is_complete || group.stages?.includes(stage.id))
            .map(({ id, name }) => {
              const checked = group.stages?.includes(id) ?? false;
              return (
                <Button
                  key={id}
                  size="sm"
                  variant="ghost"
                  className="w-full justify-between"
                  aria-pressed={checked}
                  onClick={() =>
                    edit({
                      stages: checked
                        ? group.stages?.filter((item) => item !== id)
                        : [...(group.stages ?? []), id],
                    })
                  }
                >
                  <span className="truncate">{name}</span>
                  {checked && <CheckIcon aria-hidden />}
                </Button>
              );
            })}
        {attribute === "Requester" &&
          (Object.keys(requesters) as (keyof typeof requesters)[]).map((id) => (
            <Button
              key={id}
              size="sm"
              variant="ghost"
              className="w-full justify-between"
              aria-pressed={group.requester === id}
              onClick={() => edit({ requester: group.requester === id ? "any" : id })}
            >
              {requesters[id]}
              {group.requester === id && <CheckIcon aria-hidden />}
            </Button>
          ))}
        {!labelFilters && attribute === "Risk" && (
          <FactoryRuleMenu
            label="Risk label"
            value={String(group.risk)}
            options={{ null: "Any", true: "Include risk", false: "Exclude risk" }}
            onChange={(option) => edit({ risk: option === "null" ? null : option === "true" })}
          />
        )}
        {labelFilters && attribute === "Labels" && (
          <LabelOptions
            projectId={projectId}
            labels={labelsOf(group)}
            change={(labels) => {
              const risk = labels.find((item) => item.key === "risk" && item.value == null);
              const rest = labels.filter((item) => item !== risk);
              edit({
                risk: risk ? !risk.exclude : null,
                labels: rest.length ? rest : undefined,
              });
            }}
          />
        )}
      </div>
    </div>
  );
}

export function FactoryApprovalConditions({
  groups,
  work,
  projectId,
  stages,
  labelFilters,
  change,
}: {
  groups: ConditionGroup[];
  work: FactoryWorkRules;
  projectId: string;
  stages: FactoryStage[];
  labelFilters: boolean;
  change: (groups: ConditionGroup[]) => void;
}) {
  const [nextId, setNextId] = useState(randomUUID);
  const rows =
    groups.length < 8 && groups.every((group) => parts(group, work, stages).length)
      ? [...groups, { ...allTickets, rowId: nextId }]
      : groups;
  return rows.map((group, index) => {
    const fields = parts(group, work, stages);
    const adding = index === groups.length;
    function remove() {
      change(
        groups.length === 1
          ? [{ ...allTickets, rowId: group.rowId }]
          : groups.filter((item) => item !== group),
      );
    }
    const editing = fields.length > 0 || (!adding && groups.length > 1);
    return (
      <div key={group.rowId} className={editing ? "col-span-2 mt-2" : "col-start-2 row-start-1"}>
        {index > 0 && !adding && (
          <div className="mb-2 flex items-center gap-3 text-xs font-semibold">
            <span className="h-px flex-1 bg-border" />
            OR
            <span className="h-px flex-1 bg-border" />
          </div>
        )}
        <div
          className={
            editing
              ? "flex flex-wrap items-start gap-x-2 rounded-md border bg-background px-3 py-2"
              : "flex flex-wrap items-center gap-x-1"
          }
        >
          {fields.length ? (
            <div className="min-w-0 flex-1 basis-64">
              {fields.map(({ id, name, value }, i) => (
                <div
                  key={id}
                  className="grid min-h-8 grid-cols-[2.5rem_6rem_minmax(0,1fr)] items-baseline gap-1 py-1.5"
                >
                  <span className="text-xs font-medium text-muted-foreground">
                    {i > 0 && "AND"}
                  </span>
                  <span className="text-muted-foreground">{name}</span>
                  <span className="break-words font-medium">{value}</span>
                </div>
              ))}
            </div>
          ) : (
            !adding && <span className="flex-1 text-muted-foreground">All tickets</span>
          )}
          <Popover>
            <PopoverTrigger asChild>
              <Button
                size="sm"
                variant={editing ? "outline" : "ghost"}
                type="button"
                className="ml-auto"
                aria-label={
                  editing
                    ? `Edit condition ${index + 1}`
                    : adding
                      ? "Add OR group"
                      : "Add condition"
                }
              >
                {editing ? (
                  "Edit"
                ) : (
                  <>
                    <PlusIcon aria-hidden />
                    {adding ? "Add OR group" : "Add"}
                  </>
                )}
              </Button>
            </PopoverTrigger>
            <PopoverContent
              align="end"
              className="max-h-[var(--radix-popover-content-available-height)] w-[min(28rem,90vw)] overflow-y-auto p-2"
            >
              <GroupMenu
                group={group}
                stages={stages}
                labelFilters={labelFilters}
                work={work}
                projectId={projectId}
                edit={(patch) => {
                  const next = { ...group, ...patch };
                  if (adding && !parts(next, work, stages).length) return;
                  if (!parts(next, work, stages).length && groups.length > 1 && !adding) {
                    remove();
                    return;
                  }
                  if (adding) setNextId(randomUUID());
                  change(
                    adding
                      ? [...groups, next]
                      : groups.map((item) => (item === group ? next : item)),
                  );
                }}
              />
            </PopoverContent>
          </Popover>
          {editing && (
            <Button
              size="sm"
              variant="outline"
              className="text-destructive"
              aria-label={`Delete condition ${index + 1}`}
              onClick={remove}
            >
              Delete
            </Button>
          )}
        </div>
      </div>
    );
  });
}
