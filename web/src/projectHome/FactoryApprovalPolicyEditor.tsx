import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getFactorySettings,
  updateApprovalPolicy,
  writeErrorMessage,
  type FactoryApprovalDefinition,
  type FactoryApprovalRequirement,
  type FactorySettings,
  type FactoryWorkRules,
} from "@/lib/factoryApi";
import { FactoryApprovalAuthorityPicker } from "./FactoryApprovalAuthorityPicker";

function explicitPolicy(settings: FactorySettings): FactoryWorkRules {
  const rules = structuredClone(settings.work_rules!);
  if (rules.format === 2) return rules;
  return {
    format: 2,
    kinds: rules.kinds.map((kind) => ({
      ...kind,
      land: {
        owner: { allowed: kind.land?.owner?.allowed ?? false },
        non_owner: kind.land?.non_owner == null ? null : { allowed: kind.land.non_owner.allowed },
      },
    })),
    approvals: [],
    requirements: [],
    retired_approval_ids: [],
  };
}

function definition(
  id: string,
  name: string,
  scope: FactoryApprovalDefinition["scope"],
): FactoryApprovalDefinition {
  return {
    id,
    name,
    scope,
    authority: { owner_included: false, member_ids: [], project_roles: [], actor_kind: "human" },
  };
}

/** One owner save includes both requirements and authority against the exact read revision. */
export function FactoryApprovalPolicyEditor({
  projectId,
  owner,
  active,
  available,
}: {
  projectId: string;
  owner: boolean;
  active: boolean;
  available: boolean;
}) {
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [source, setSource] = useState<FactorySettings | null>(null);
  const [draft, setDraft] = useState<FactoryWorkRules | null>(null);
  const [approvalKeys, setApprovalKeys] = useState<string[]>([]);
  const [chosen, setChosen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const loadSession = useRef(0);
  if (!owner || !active || !available) return null;

  async function start() {
    const session = ++loadSession.current;
    setOpen(true);
    setLoading(true);
    setError(null);
    setSource(null);
    setDraft(null);
    setConfirmed(false);
    try {
      const current = await getFactorySettings(projectId);
      if (session !== loadSession.current) return;
      if (
        current.approval_policy_available !== true ||
        !current.work_rules ||
        !current.work_rules_fingerprint ||
        ![1, 2].includes(current.work_rules.format)
      ) {
        throw new Error(
          current.work_rules_error ||
            "This server cannot edit approval policies. Reload after it is upgraded.",
        );
      }
      setSource(current);
      const initial = explicitPolicy(current);
      setDraft(initial);
      setApprovalKeys((initial.approvals ?? []).map(() => crypto.randomUUID()));
      setChosen(current.work_rules.format === 2);
    } catch (cause) {
      if (session === loadSession.current) setError(writeErrorMessage(cause));
    } finally {
      if (session === loadSession.current) setLoading(false);
    }
  }
  function change(value: FactoryWorkRules) {
    setDraft(value);
    setConfirmed(false);
  }
  function choose(preset: boolean) {
    if (!draft) return;
    let value = {
      ...draft,
      approvals: [] as FactoryApprovalDefinition[],
      requirements: [] as FactoryApprovalRequirement[],
    };
    if (preset) {
      value.approvals = [
        definition("approved", "Technical review", "deliverable_revision"),
        definition("product-ok", "Product approval", "ticket"),
        definition("risk-ok", "Risk acceptance", "ticket"),
        definition("owner-ok", "External contribution acceptance", "deliverable_revision"),
      ];
      value.approvals.forEach((item) => {
        item.authority.owner_included = true;
      });
      value.requirements = [
        {
          id: "technical-review",
          approval_id: "approved",
          when: { kinds: [], risk: "any", requesters: [] },
        },
        {
          id: "product-review",
          approval_id: "product-ok",
          when: { kinds: ["feature"], risk: "any", requesters: ["member", "external"] },
        },
        {
          id: "risk-acceptance",
          approval_id: "risk-ok",
          when: { kinds: [], risk: "present", requesters: [] },
        },
        {
          id: "external-acceptance",
          approval_id: "owner-ok",
          when: { kinds: [], risk: "any", requesters: ["external"] },
        },
      ];
      const kinds = new Set(value.kinds.map((kind) => kind.id));
      value.requirements = value.requirements.filter((row) =>
        row.when.kinds.every((kind) => kinds.has(kind)),
      );
    }
    setApprovalKeys(value.approvals.map(() => crypto.randomUUID()));
    change(value);
    setChosen(true);
  }
  async function save() {
    if (!source?.work_rules_fingerprint || !draft || !chosen || !confirmed) return;
    setSaving(true);
    setError(null);
    try {
      const saved = await updateApprovalPolicy(
        projectId,
        draft,
        source.work_rules_fingerprint,
        confirmed,
      );
      client.setQueryData(factoryKeys.settings(projectId), saved);
      await client.invalidateQueries({ queryKey: ["factory", projectId, "ticket"] });
      setOpen(false);
      setDraft(null);
    } catch (cause) {
      setError(writeErrorMessage(cause));
    } finally {
      setSaving(false);
    }
  }
  if (!open)
    return (
      <Button variant="outline" onClick={() => void start()}>
        Configure approval policy
      </Button>
    );
  const approvals = draft?.approvals ?? [];
  const requirements = draft?.requirements ?? [];
  return (
    <section aria-label="Approval policy editor" className="space-y-4 rounded-xl border p-4">
      <h4 className="font-medium">Approval requirements and who can approve</h4>
      {loading && <p role="status">Loading current policy…</p>}
      {error && (
        <p role="alert">
          {error} Your draft is retained. If the policy changed, review the current policy before
          trying a new save.
        </p>
      )}
      {!loading && !draft && <Button onClick={() => void start()}>Retry loading policy</Button>}
      {source && draft && (
        <>
          <p>
            {source.work_rules_state === "unconfigured"
              ? "Not configured: legacy protections still apply."
              : source.work_rules?.format === 1
                ? "Legacy policy: existing protections still apply."
                : requirements.length
                  ? "Explicit configured policy."
                  : "Explicit policy with no approval requirements."}
          </p>
          {source.work_rules?.format === 1 && (
            <details>
              <summary>Review current protections before conversion</summary>
              <p>
                Legacy review requires an approved commit. Risk adds risk-ok; external requests add
                owner-ok for the commit. Kind and requester profiles can add product approval or
                block landing. Conversion replaces these approval rules and resets prior grants; no
                settings change until you save.
              </p>
              {source.work_rules.kinds.map((kind) => (
                <p key={kind.id}>
                  {kind.name}: owner {JSON.stringify(kind.land?.owner)}; other requester{" "}
                  {JSON.stringify(kind.land?.non_owner)}
                </p>
              ))}
            </details>
          )}
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              disabled={saving}
              onClick={() => {
                setChosen(true);
                setConfirmed(false);
              }}
            >
              Configure approvals
            </Button>
            <Button variant="outline" disabled={saving} onClick={() => choose(false)}>
              No approval requirements
            </Button>
            <Button variant="outline" disabled={saving} onClick={() => choose(true)}>
              Preview development preset
            </Button>
          </div>
          <p>
            Only people with current Edit access or higher can sign. Editing this policy remains
            owner-only. Presets are editable choices; their names create no hidden requirements.
          </p>
          <details>
            <summary>Kind guidance</summary>
            <p>
              Changing who may file is a policy change and invalidates prior approvals. Names and
              start guidance preserve them.
            </p>
            {draft.kinds.map((kind, index) => {
              const update = (next: typeof kind) => {
                const kinds = [...draft.kinds];
                kinds[index] = next;
                change({ ...draft, kinds });
              };
              return (
                <fieldset key={kind.id} className="space-y-2 rounded border p-3" disabled={saving}>
                  <legend>{kind.id}</legend>
                  <label className="block">
                    Kind name
                    <input
                      aria-label={`Kind ${kind.id} name`}
                      value={kind.name}
                      maxLength={80}
                      onChange={(event) => update({ ...kind, name: event.target.value })}
                    />
                  </label>
                  <label className="block">
                    Who may file
                    <select
                      aria-label={`Kind ${kind.id} filing`}
                      value={kind.file_by ?? "existing_editors"}
                      onChange={(event) =>
                        update({
                          ...kind,
                          file_by: event.target.value as "owner" | "existing_editors",
                        })
                      }
                    >
                      <option value="existing_editors">Existing Editors</option>
                      <option value="owner">Project owner</option>
                    </select>
                  </label>
                  <label className="block">
                    Start guidance
                    <textarea
                      aria-label={`Kind ${kind.id} guidance`}
                      value={kind.start?.instructions ?? ""}
                      maxLength={512}
                      onChange={(event) =>
                        update({ ...kind, start: { instructions: event.target.value } })
                      }
                    />
                  </label>
                </fieldset>
              );
            })}
          </details>
          {approvals.map((approval, index) => (
            <fieldset
              key={approvalKeys[index]}
              className="space-y-2 rounded border p-3"
              disabled={saving}
            >
              <legend>Approval {index + 1}</legend>
              <label className="block">
                Stable approval ID{" "}
                <input
                  aria-label={`Approval ${index + 1} ID`}
                  className="rounded border p-1"
                  value={approval.id}
                  disabled={source.work_rules?.approvals?.some((item) => item.id === approval.id)}
                  maxLength={64}
                  onChange={(event) => {
                    const next = [...approvals];
                    next[index] = { ...approval, id: event.target.value };
                    change({ ...draft, approvals: next });
                  }}
                />
              </label>
              <label className="block">
                Name{" "}
                <input
                  aria-label={`Approval ${index + 1} name`}
                  className="rounded border p-1"
                  value={approval.name}
                  maxLength={80}
                  onChange={(event) => {
                    const next = [...approvals];
                    next[index] = { ...approval, name: event.target.value };
                    change({ ...draft, approvals: next });
                  }}
                />
              </label>
              <label className="block">
                Scope{" "}
                <select
                  aria-label={`Approval ${index + 1} scope`}
                  value={approval.scope}
                  onChange={(event) => {
                    const next = [...approvals];
                    next[index] = {
                      ...approval,
                      scope: event.target.value as FactoryApprovalDefinition["scope"],
                    };
                    change({ ...draft, approvals: next });
                  }}
                >
                  <option value="ticket">Whole ticket — no Git commit needed</option>
                  <option value="deliverable_revision">Specific deliverable revision</option>
                </select>
              </label>
              <FactoryApprovalAuthorityPicker
                projectId={projectId}
                authority={approval.authority}
                active={active}
                disabled={saving}
                onChange={(authority) => {
                  const next = [...approvals];
                  next[index] = { ...approval, authority };
                  change({ ...draft, approvals: next });
                }}
              />
              <Button
                variant="outline"
                onClick={() => {
                  setApprovalKeys(approvalKeys.filter((_, i) => i !== index));
                  change({
                    ...draft,
                    approvals: approvals.filter((_, i) => i !== index),
                    requirements: requirements.filter((row) => row.approval_id !== approval.id),
                  });
                }}
              >
                Remove approval and its requirements
              </Button>
            </fieldset>
          ))}
          <Button
            variant="outline"
            disabled={saving || approvals.length >= 16}
            onClick={() => {
              setChosen(true);
              setApprovalKeys([...approvalKeys, crypto.randomUUID()]);
              change({ ...draft, approvals: [...approvals, definition("", "", "ticket")] });
            }}
          >
            Add approval type
          </Button>
          <h4 className="font-medium">When approvals apply</h4>
          {requirements.length === 0 && (
            <p>No requirements selected. Approval definitions alone require nothing.</p>
          )}
          {requirements.map((row, index) => {
            const update = (next: FactoryApprovalRequirement) => {
              const rows = [...requirements];
              rows[index] = next;
              change({ ...draft, requirements: rows });
            };
            return (
              <fieldset
                key={row.id}
                className="flex flex-wrap items-center gap-2 rounded border p-3"
                disabled={saving}
              >
                <legend>Requirement {index + 1}</legend>
                <label>
                  Approval{" "}
                  <select
                    aria-label={`Requirement ${index + 1} approval`}
                    value={row.approval_id}
                    onChange={(event) => update({ ...row, approval_id: event.target.value })}
                  >
                    <option value="">Choose an approval</option>
                    {approvals.map((item, i) => (
                      <option key={approvalKeys[i]} value={item.id}>
                        {item.name || item.id}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Kind (none selected means any){" "}
                  <select
                    aria-label={`Requirement ${index + 1} kind`}
                    multiple
                    value={row.when.kinds}
                    onChange={(event) =>
                      update({
                        ...row,
                        when: {
                          ...row.when,
                          kinds: Array.from(
                            event.target.selectedOptions,
                            (option) => option.value,
                          ).filter(Boolean),
                        },
                      })
                    }
                  >
                    {draft.kinds.map((kind) => (
                      <option key={kind.id} value={kind.id}>
                        {kind.name}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Risk{" "}
                  <select
                    aria-label={`Requirement ${index + 1} risk`}
                    value={row.when.risk}
                    onChange={(event) =>
                      update({
                        ...row,
                        when: {
                          ...row.when,
                          risk: event.target.value as "any" | "present" | "absent",
                        },
                      })
                    }
                  >
                    <option value="any">Any risk state</option>
                    <option value="present">Risk label present</option>
                    <option value="absent">Risk label absent</option>
                  </select>
                </label>
                <label>
                  Requester (none selected means any){" "}
                  <select
                    aria-label={`Requirement ${index + 1} requester`}
                    multiple
                    value={row.when.requesters}
                    onChange={(event) =>
                      update({
                        ...row,
                        when: {
                          ...row.when,
                          requesters: Array.from(
                            event.target.selectedOptions,
                            (option) => option.value,
                          ).filter(Boolean) as FactoryApprovalRequirement["when"]["requesters"],
                        },
                      })
                    }
                  >
                    <option value="project_owner">Project owner</option>
                    <option value="member">Other identified requester</option>
                    <option value="external">External reference</option>
                    <option value="unknown">Unknown</option>
                  </select>
                </label>
                <Button
                  variant="outline"
                  onClick={() =>
                    change({ ...draft, requirements: requirements.filter((_, i) => i !== index) })
                  }
                >
                  Remove requirement
                </Button>
              </fieldset>
            );
          })}
          <Button
            variant="outline"
            disabled={saving || requirements.length >= 32}
            onClick={() => {
              setChosen(true);
              change({
                ...draft,
                requirements: [
                  ...requirements,
                  {
                    id: crypto.randomUUID(),
                    approval_id: approvals[0]?.id ?? "",
                    when: { kinds: [], risk: "any", requesters: [] },
                  },
                ],
              });
            }}
          >
            Add requirement
          </Button>
          <p>
            Conditions in a requirement all apply together. Requirements that match add together.
            Semantic policy and membership changes invalidate prior grants; renames and no-op
            sharing saves preserve them. Pausing availability preserves otherwise-current grants.
          </p>
          <label className="flex gap-2">
            <input
              type="checkbox"
              checked={confirmed}
              disabled={saving || !chosen}
              onChange={(event) => setConfirmed(event.target.checked)}
            />
            I reviewed these requirements, signers and scopes, including any removed protections and
            reset of existing approvals.
          </label>
          <Button disabled={saving || !chosen || !confirmed} onClick={() => void save()}>
            {saving ? "Saving…" : "Save approval policy"}
          </Button>
        </>
      )}
      <Button
        variant="outline"
        disabled={saving}
        onClick={() => {
          loadSession.current++;
          setLoading(false);
          setOpen(false);
          setDraft(null);
          setError(null);
        }}
      >
        Cancel
      </Button>
    </section>
  );
}
