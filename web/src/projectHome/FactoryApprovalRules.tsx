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
const selectStyle = "rounded-md border bg-background p-2";
function signer(key: string) {
  if (key === "approved") return "Owner or reviewer · exact commit";
  if (key === "owner-ok") return "Owner · exact commit";
  if (key === "product-ok" || key === "risk-ok") return "Owner or Manager";
  return "Project owner";
}

function describe(condition: ApprovalCondition) {
  return (
    [
      condition.kinds.join(", "),
      condition.requester !== "any" && requesters[condition.requester],
      condition.risk !== null && (condition.risk ? "With risk" : "Without risk"),
    ]
      .filter(Boolean)
      .join(" · ") || "All tickets"
  );
}

function approvalDocument(work: FactoryWorkRules, draft: DraftRule[]): FactoryWorkRules {
  const approvals = draft.map(({ key, name, enabled, required, when }) => ({
    key,
    name,
    enabled,
    required,
    when: when.map(({ requester, kinds, risk }) => ({ requester, kinds, risk })),
  }));
  if (work.format === 2) return { ...work, approvals };
  // The server included every legacy profile requirement in the initial rules.
  return {
    ...work,
    format: 2,
    approvals,
    kinds: work.kinds.map((kind) => ({
      ...kind,
      land: {
        owner: { allowed: kind.land?.owner?.allowed ?? true, requires: [] },
        non_owner: kind.land?.non_owner ? { ...kind.land.non_owner, requires: [] } : null,
      },
    })),
  };
}

export function FactoryApprovalRules({
  projectId,
  work,
  defaults,
  rules,
  fingerprint,
}: {
  projectId: string;
  work: FactoryWorkRules;
  defaults: ApprovalRule[];
  rules: ApprovalRule[];
  fingerprint?: string;
}) {
  const client = useQueryClient();
  const [draft, setDraft] = useState<{ rules: DraftRule[]; fingerprint: string } | null>(null);
  const save = useMutation({
    mutationFn: (next: NonNullable<typeof draft>) =>
      updateWorkRules(projectId, approvalDocument(work, next.rules), next.fingerprint),
    onError: () => client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) }),
    onSuccess: async (settings) => {
      const queryKey = factoryKeys.settings(projectId);
      await client.cancelQueries({ queryKey, exact: true });
      client.setQueryData(queryKey, settings);
      void client.invalidateQueries({ queryKey: ["project-config", projectId] });
      setDraft(null);
    },
  });
  if (!draft || !fingerprint)
    return (
      <>
        <p>Required approvals guide landing. Pending approvals never block Done.</p>
        {rules.length === 0 && <p>No approvals configured.</p>}
        {rules.map((rule) => (
          <div className="space-y-1 border-t pt-3" key={rule.key}>
            <p className="break-words">
              <strong>{rule.name}</strong> ·{" "}
              {!rule.enabled ? "Disabled" : rule.required ? "Required to land" : "Informational"}
            </p>
            <p>{rule.when.map(describe).join(" or ")}</p>
            <p className="text-muted-foreground">{signer(rule.key)}</p>
          </div>
        ))}
        {fingerprint && (
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              save.reset();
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
  const missing = defaults.filter((rule) => !current.some((item) => item.key === rule.key));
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
              <label>
                Effect{" "}
                <select
                  className={selectStyle}
                  value={rule.required ? "required" : "info"}
                  onChange={(e) => update({ required: e.target.value === "required" })}
                >
                  <option value="info">Informational</option>
                  <option value="required">Required to land</option>
                </select>
              </label>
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
                    <select
                      aria-label="Requester"
                      className={selectStyle}
                      value={condition.requester}
                      onChange={(e) =>
                        edit({ requester: e.target.value as ApprovalCondition["requester"] })
                      }
                    >
                      {Object.entries(requesters).map(([value, name]) => (
                        <option key={value} value={value}>
                          {name}
                        </option>
                      ))}
                    </select>
                    <select
                      aria-label="Risk label"
                      className={selectStyle}
                      value={String(condition.risk)}
                      onChange={(e) =>
                        edit({ risk: e.target.value === "null" ? null : e.target.value === "true" })
                      }
                    >
                      <option value="null">Any risk</option>
                      <option value="true">With risk</option>
                      <option value="false">Without risk</option>
                    </select>
                  </div>
                  <details>
                    <summary className="cursor-pointer">
                      Ticket kinds · {condition.kinds.join(", ") || "All kinds"}
                    </summary>
                    <div className="flex flex-wrap gap-3 py-2">
                      {work.kinds.map((kind) => (
                        <label key={kind.id}>
                          <input
                            type="checkbox"
                            checked={condition.kinds.includes(kind.id)}
                            onChange={(e) =>
                              edit({
                                kinds: e.target.checked
                                  ? [...condition.kinds, kind.id]
                                  : condition.kinds.filter((k) => k !== kind.id),
                              })
                            }
                          />{" "}
                          {kind.name}
                        </label>
                      ))}
                    </div>
                  </details>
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
      {missing.length > 0 && (
        <div className="space-y-2">
          <p>
            Restoring a built-in approval reuses its existing ticket labels and signer permissions.
          </p>
          <div className="flex flex-wrap gap-2">
            {missing.map((rule) => (
              <Button
                key={rule.key}
                size="sm"
                variant="outline"
                disabled={current.length >= 20}
                onClick={() => change([...current, editable(rule)])}
              >
                Restore {rule.name}
              </Button>
            ))}
          </div>
        </div>
      )}
      {stale && <p role="alert">Work rules changed. Cancel and reopen before saving.</p>}
      {save.isError && <p role="alert">{writeErrorMessage(save.error)}</p>}
      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="outline"
          disabled={draft.rules.length >= 20}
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
          onClick={() => save.mutate(draft)}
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
