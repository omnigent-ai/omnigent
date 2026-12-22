import { useState } from "react";
import { CheckIcon, ChevronRightIcon, PlusIcon, XIcon } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  listProjectTickets,
  type ApprovalCondition,
  type ApprovalLabelFilter,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { randomUUID } from "@/lib/randomUUID";
import { FactoryRuleMenu } from "./FactoryRuleMenu";

// Sign-off and ask actions manage these labels independently of ticket edits.
const reserved = new Set([
  "needs-human",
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

function parts(group: ApprovalCondition, work: FactoryWorkRules) {
  const kinds = group.kinds.map((id) => work.kinds.find((kind) => kind.id === id)?.name ?? id);
  return [
    ...(group.no_kind ? ["No kind"] : kinds.length ? ["Ticket kind: " + kinds.join(", ")] : []),
    ...(group.requester === "any" ? [] : [requesters[group.requester]]),
    ...labelsOf(group).map(
      ({ key, value, exclude }) =>
        `Labels ${exclude ? "do not include" : "include"} ${key}${value == null ? "" : " = " + value}`,
    ),
  ];
}

export function describe(group: ApprovalCondition, work: FactoryWorkRules) {
  return parts(group, work).join(" AND ") || "All tickets";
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
      {reserved.has(key) && (
        <p className="text-xs">This label is reserved for asks or sign-offs.</p>
      )}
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
  labelFilters,
  edit,
}: {
  group: ApprovalCondition;
  work: FactoryWorkRules;
  projectId: string;
  labelFilters: boolean;
  edit: (fields: Partial<ApprovalCondition>) => void;
}) {
  const [attribute, setAttribute] = useState("Ticket kind");
  const choices = [{ id: "", name: "No kind" }, ...work.kinds];
  return (
    <div className="flex flex-wrap gap-2">
      <div className="min-w-32 flex-1">
        {["Ticket kind", "Requester", "Labels"].map((name) => (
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
        {attribute === "Labels" &&
          (labelFilters ? (
            <LabelOptions
              projectId={projectId}
              labels={labelsOf(group)}
              change={(labels) => {
                const risk = labels.find((item) => item.key === "risk" && item.value == null);
                const rest = labels.filter((item) => item !== risk);
                edit({
                  risk: risk ? !risk.exclude : null,
                  labels: rest.length || group.labels ? rest : undefined,
                });
              }}
            />
          ) : (
            <FactoryRuleMenu
              label="Labels"
              value={String(group.risk)}
              options={{ null: "Any", true: "Include risk", false: "Exclude risk" }}
              onChange={(option) => edit({ risk: option === "null" ? null : option === "true" })}
            />
          ))}
      </div>
    </div>
  );
}

export function FactoryApprovalConditions({
  groups,
  work,
  projectId,
  labelFilters,
  change,
}: {
  groups: ConditionGroup[];
  work: FactoryWorkRules;
  projectId: string;
  labelFilters: boolean;
  change: (groups: ConditionGroup[]) => void;
}) {
  const [nextId, setNextId] = useState(randomUUID);
  const rows =
    groups.length < 8 && groups.every((group) => parts(group, work).length)
      ? [...groups, { ...allTickets, rowId: nextId }]
      : groups;
  return rows.map((group, index) => {
    const fields = parts(group, work);
    const adding = index === groups.length;
    function remove() {
      change(
        groups.length === 1
          ? [{ ...allTickets, rowId: group.rowId }]
          : groups.filter((item) => item !== group),
      );
    }
    return (
      <div
        key={group.rowId}
        className={
          adding || (!fields.length && groups.length === 1)
            ? "col-start-2 row-start-1"
            : "col-span-2 mt-1 space-y-1"
        }
      >
        {index > 0 && !adding && <p className="text-xs text-muted-foreground">OR</p>}
        <div className="flex items-center gap-1">
          {!fields.length && !adding && <span className="text-muted-foreground">All tickets</span>}
          <Popover>
            <PopoverTrigger asChild>
              <Button
                size="sm"
                variant="ghost"
                type="button"
                className={
                  fields.length
                    ? "h-auto min-w-0 shrink flex-wrap justify-start gap-1.5 whitespace-normal px-0 py-1"
                    : "ml-auto"
                }
                aria-label={
                  fields.length || (!adding && groups.length > 1)
                    ? `Edit condition ${index + 1}`
                    : "Add condition"
                }
              >
                {fields.length ? (
                  fields.map((field, i) => (
                    <span key={field} className="inline-flex min-w-0 items-center gap-1.5">
                      {i > 0 && <span className="text-xs text-muted-foreground">AND</span>}
                      <span className="rounded-md border bg-muted/40 px-2 py-1 break-all">
                        {field}
                      </span>
                    </span>
                  ))
                ) : (
                  <>
                    <PlusIcon aria-hidden />
                    Add
                  </>
                )}
              </Button>
            </PopoverTrigger>
            <PopoverContent
              align={fields.length ? "start" : "end"}
              className="max-h-[var(--radix-popover-content-available-height)] w-[min(28rem,90vw)] overflow-y-auto p-2"
            >
              <GroupMenu
                group={group}
                work={work}
                projectId={projectId}
                labelFilters={labelFilters}
                edit={(patch) => {
                  const next = { ...group, ...patch };
                  if (adding && !parts(next, work).length) return;
                  if (!parts(next, work).length && groups.length > 1 && !adding) {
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
          {!adding && (fields.length > 0 || groups.length > 1) && (
            <Button
              size="icon"
              variant="ghost"
              aria-label={`Remove condition ${index + 1}`}
              onClick={remove}
            >
              <XIcon aria-hidden />
            </Button>
          )}
        </div>
      </div>
    );
  });
}
