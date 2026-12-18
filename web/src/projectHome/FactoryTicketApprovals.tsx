import { useState } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  decideTicketApproval,
  factoryKeys,
  getTicketApprovals,
  saveTicketApprovals,
  writeErrorMessage,
  type Ticket,
  type TicketApprovalRule,
  type TicketApprovalSettings,
} from "@/lib/factoryApi";

const requesters = {
  any: "Any requester",
  owner: "Requested by project owner",
  non_owner: "Requested by someone else",
  external: "External requester",
};

function conditions(rule: TicketApprovalRule) {
  return (
    [
      rule.kind && `Kind: ${rule.kind}`,
      rule.risk && "Has risk label",
      rule.requester !== "any" && requesters[rule.requester],
    ]
      .filter(Boolean)
      .join(" · ") || "All tickets"
  );
}

export function ApprovalSettings({
  projectId,
  settings,
  repairToken,
  owner,
  kinds,
}: {
  projectId: string;
  settings: TicketApprovalSettings | null;
  repairToken?: string;
  owner: boolean;
  kinds: { id: string; name: string }[];
}) {
  const client = useQueryClient();
  const [draft, setDraft] = useState<TicketApprovalSettings | null>(null);
  const save = useMutation({
    mutationFn: (next: TicketApprovalSettings) => saveTicketApprovals(projectId, next),
    onError: () => client.invalidateQueries({ queryKey: factoryKeys.settings(projectId) }),
    onSuccess: async (updated) => {
      const queryKey = factoryKeys.settings(projectId);
      await client.cancelQueries({ queryKey, exact: true });
      client.setQueryData(queryKey, updated);
      setDraft(null);
    },
  });
  if (!owner || !draft) {
    if (!settings)
      return (
        <>
          <p role="alert">Ticket approval settings are unavailable.</p>
          {owner && repairToken && (
            <Button
              size="sm"
              variant="outline"
              onClick={() => {
                save.reset();
                setDraft({ revision: 0, rules: [], repair_token: repairToken });
              }}
            >
              Reset ticket approvals
            </Button>
          )}
        </>
      );
    return (
      <>
        <p>
          Only the project owner can approve or withdraw. Ticket approvals never block Done and
          survive ticket edits.
        </p>
        {settings.rules.length === 0 && <p>No ticket approvals configured.</p>}
        {settings.rules.map((rule) => (
          <p key={rule.id} className="break-words">
            <strong>{rule.name}</strong> · {conditions(rule)}
          </p>
        ))}
        {owner && (
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              save.reset();
              setDraft(settings);
            }}
          >
            Edit ticket approvals
          </Button>
        )}
      </>
    );
  }
  const { rules } = draft;
  const change = (next: TicketApprovalRule[]) => setDraft({ ...draft, rules: next });
  return (
    <fieldset disabled={save.isPending} className="min-w-0 space-y-3">
      {draft.repair_token && (
        <p role="alert">
          Saving replaces the unreadable settings. Previous approvals will remain in ticket history
          only. Cancel to keep the current settings.
        </p>
      )}
      <p>
        Each approval applies when all its conditions match. Renaming keeps decisions. Removing an
        approval removes it from all tickets, but preserves its history.
      </p>
      {rules.map((rule, index) => {
        function update(fields: Partial<TicketApprovalRule>) {
          change(rules.map((item, i) => (i === index ? { ...item, ...fields } : item)));
        }
        return (
          <fieldset
            key={rule.id ?? index}
            className="flex min-w-0 flex-wrap items-end gap-3 rounded-lg border p-3"
          >
            <legend>Approval {index + 1}</legend>
            <label>
              Approval name
              <input
                className="block w-full rounded border bg-background p-2"
                value={rule.name}
                maxLength={80}
                onChange={(e) => update({ name: e.target.value })}
              />
            </label>
            <label>
              Ticket kind
              <select
                className="block max-w-full rounded border bg-background p-2"
                value={rule.kind ?? ""}
                onChange={(e) => update({ kind: e.target.value || null })}
              >
                <option value="">Any kind</option>
                {rule.kind && !kinds.some((k) => k.id === rule.kind) && (
                  <option value={rule.kind}>{rule.kind} (unavailable)</option>
                )}
                {kinds.map((k) => (
                  <option key={k.id} value={k.id}>
                    {k.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Requester
              <select
                className="block max-w-full rounded border bg-background p-2"
                value={rule.requester}
                onChange={(e) =>
                  update({ requester: e.target.value as TicketApprovalRule["requester"] })
                }
              >
                {Object.entries(requesters).map(([key, text]) => (
                  <option key={key} value={key}>
                    {text}
                  </option>
                ))}
              </select>
            </label>
            <label>
              <input
                type="checkbox"
                checked={rule.risk}
                onChange={(e) => update({ risk: e.target.checked })}
              />{" "}
              Only with risk label
            </label>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => change(draft.rules.filter((_, i) => i !== index))}
            >
              Remove
            </Button>
          </fieldset>
        );
      })}
      <div className="flex flex-wrap gap-2">
        <Button
          variant="outline"
          size="sm"
          disabled={draft.rules.length >= 16}
          onClick={() =>
            change([
              ...draft.rules,
              { id: null, name: "", kind: null, requester: "any", risk: false },
            ])
          }
        >
          Add approval
        </Button>
        <Button
          size="sm"
          disabled={draft.rules.some((rule) => !rule.name.trim())}
          onClick={() => save.mutate(draft)}
        >
          {draft.repair_token ? "Replace ticket approvals" : "Save ticket approvals"}
        </Button>
        <Button variant="ghost" size="sm" onClick={() => setDraft(null)}>
          Cancel
        </Button>
      </div>
      {save.isError && <p role="alert">{writeErrorMessage(save.error)}</p>}
    </fieldset>
  );
}

export function TicketApprovals({
  projectId,
  ticket,
  owner,
  revision,
}: {
  projectId: string;
  ticket: Pick<Ticket, "id" | "last_position">;
  owner: boolean;
  revision: number;
}) {
  const [open, setOpen] = useState(false);
  const client = useQueryClient();
  const key = factoryKeys.ticket(projectId, ticket.id);
  const query = useQuery({
    queryKey: [...key, "approvals", revision, ticket.last_position],
    queryFn: ({ signal }) => getTicketApprovals(projectId, ticket.id, signal),
    enabled: open,
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: false,
  });
  const decide = useMutation({
    mutationFn: (decision: Parameters<typeof decideTicketApproval>[2]) =>
      decideTicketApproval(projectId, ticket.id, decision),
    onSettled: () => client.invalidateQueries({ queryKey: key }),
  });
  const view = query.data;
  return (
    <div className="my-2 space-y-2 text-sm">
      <Button size="sm" variant="outline" aria-expanded={open} onClick={() => setOpen(!open)}>
        Ticket approvals
      </Button>
      {open && (
        <>
          <p className="text-muted-foreground">
            Only the project owner can decide. Pending approvals don’t block Done.
          </p>
          {query.isError ? (
            <p role="alert">
              Couldn’t load approvals.{" "}
              <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
                Retry
              </Button>
            </p>
          ) : !view ? (
            <p role="status">Loading approvals…</p>
          ) : (
            <>
              {!view.rows.length && <p>No approvals apply to this ticket.</p>}
              {view.rows.map((row) => (
                <div
                  key={row.id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border p-3"
                >
                  <div className="min-w-0 break-words">
                    <strong>{row.name}</strong> · {row.approved ? "Approved" : "Pending"}
                    <p className="text-xs text-muted-foreground">
                      {row.applies
                        ? conditions(row)
                        : "Previously approved · conditions no longer match"}
                    </p>
                  </div>
                  {owner && (
                    <Button
                      variant="outline"
                      size="sm"
                      aria-disabled={query.isFetching || decide.isPending}
                      aria-label={`${row.approved ? "Withdraw" : "Approve"} ${row.name}`}
                      onClick={() => {
                        if (query.isFetching || decide.isPending) return;
                        decide.mutate({
                          id: row.id,
                          approved: !row.approved,
                          revision: view.revision,
                          last_position: view.last_position,
                        });
                      }}
                    >
                      {row.approved ? "Withdraw" : "Approve"}
                    </Button>
                  )}
                </div>
              ))}
            </>
          )}
          {decide.isError && <p role="alert">{writeErrorMessage(decide.error)}</p>}
        </>
      )}
    </div>
  );
}
