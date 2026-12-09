import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  getIdentityPlacement,
  updateIdentityPlacement,
  type IdentityPlacementView,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

export function FactoryIdentityPlacement({
  projectId,
  identityId,
  onSaved,
}: {
  projectId: string;
  identityId: string;
  onSaved: () => Promise<unknown>;
}) {
  const [refused, setRefused] = useState<number | null>(null);
  const [saved, setSaved] = useState(false);
  const placement = useQuery({
    queryKey: ["factory", projectId, "identity-placement", identityId],
    queryFn: () => getIdentityPlacement(projectId, identityId),
    enabled: refused === null,
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const refusalStatus =
    refused ?? (placement.error instanceof ApiError ? placement.error.status : null);
  if (refusalStatus === 404) {
    return (
      <p role="status">
        This server doesn't support role placement editing yet, or the role is unavailable.
      </p>
    );
  }
  if (refusalStatus === 401 || refusalStatus === 403) {
    return <p role="status">Manager access is required to change this role's placement.</p>;
  }
  if (placement.isError)
    return <p role="status">Couldn't load placement. Reopen settings to retry.</p>;
  if (!placement.data) return <p>Loading placement choices…</p>;
  return (
    <>
      {saved && (
        <p role="status">
          Saved. The new placement and agent apply at the next start; running sessions stay
          unchanged.
        </p>
      )}
      <PlacementForm
        key={`${identityId}:${placement.dataUpdatedAt}`}
        projectId={projectId}
        identityId={identityId}
        view={placement.data}
        reload={() => placement.refetch()}
        refuse={setRefused}
        onSaved={async () => {
          await onSaved();
          await placement.refetch();
          setSaved(true);
        }}
      />
    </>
  );
}

function PlacementForm({
  projectId,
  identityId,
  view,
  reload,
  refuse,
  onSaved,
}: {
  projectId: string;
  identityId: string;
  view: IdentityPlacementView;
  reload: () => Promise<unknown>;
  refuse: (status: number) => void;
  onSaved: () => Promise<unknown>;
}) {
  const [placement, setPlacement] = useState("");
  const [agent, setAgent] = useState("");
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [message, setMessage] = useState("");
  const [agentChoices, setAgentChoices] = useState(view.choices.agent);
  const [agentNextAfter, setAgentNextAfter] = useState(view.agent_next_after);
  const [loadingAgents, setLoadingAgents] = useState(false);
  async function loadMoreAgents() {
    if (!agentNextAfter) return;
    setLoadingAgents(true);
    setMessage("");
    try {
      const page = await getIdentityPlacement(projectId, identityId, agentNextAfter);
      setAgentChoices((previous) => {
        const choices = new Map(previous.map((item) => [JSON.stringify(item.choice), item]));
        for (const item of page.choices.agent) choices.set(JSON.stringify(item.choice), item);
        return [...choices.values()];
      });
      setAgentNextAfter(page.agent_next_after);
    } catch (error) {
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        refuse(error.status);
      } else {
        setMessage("Couldn't load more agents. Try again.");
      }
    } finally {
      setLoadingAgents(false);
    }
  }
  async function save() {
    setBusy(true);
    setMessage("");
    try {
      await updateIdentityPlacement(projectId, identityId, {
        ...(placement !== "" && { placement: view.choices.placement[Number(placement)].choice }),
        ...(agent !== "" && { agent: agentChoices[Number(agent)].choice }),
        expected: view.expected,
      });
      setPlacement("");
      setAgent("");
      await onSaved();
    } catch (error) {
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        refuse(error.status);
      } else if (error instanceof ApiError && error.status === 409) {
        setConflict(true);
        setMessage("This role's settings changed. Reload the current values before saving again.");
      } else {
        setMessage(error instanceof Error ? error.message : "Couldn't save placement.");
      }
    } finally {
      setBusy(false);
    }
  }
  return (
    <section aria-label="Role placement" className="space-y-3 border-t pt-3">
      <p>
        Choose settings the owner already set up. Saving starts nothing and leaves running sessions
        alone.
      </p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt>Host</dt>
        <dd>{view.host_name ?? "Not configured or unavailable"}</dd>
        <dt>Working directory</dt>
        <dd>{view.workspace ?? "Not configured"}</dd>
        <dt>Worktree</dt>
        <dd>{view.use_worktree ? "Enabled" : "Not enabled"}</dd>
        <dt>Base branch</dt>
        <dd>{view.base_branch ?? "Default branch"}</dd>
        <dt>Agent</dt>
        <dd>{view.agent_name ?? "Not configured"}</dd>
      </dl>
      {Object.entries(view.unavailable).map(([key, reason]) => (
        <p key={key} role="status">
          {reason}
        </p>
      ))}
      <label className="block space-y-1">
        <span>Role placement</span>
        <select
          className="block w-full rounded-md border bg-background p-2"
          value={placement}
          onChange={(event) => setPlacement(event.target.value)}
          disabled={busy || conflict || !view.can_edit.includes("placement")}
        >
          <option value="">Keep the current placement</option>
          {view.choices.placement.map((item, index) => (
            <option key={JSON.stringify(item.choice)} value={index}>
              {item.label}
              {item.host_name ? ` · ${item.host_name}` : ""}
              {item.workspace ? ` · ${item.workspace}` : ""}
              {item.online === false ? " · offline" : ""}
              {item.unavailable ? ` · ${item.unavailable}` : ""}
            </option>
          ))}
        </select>
      </label>
      <label className="block space-y-1">
        <span>Role agent</span>
        <select
          className="block w-full rounded-md border bg-background p-2"
          value={agent}
          onChange={(event) => setAgent(event.target.value)}
          disabled={busy || conflict || !view.can_edit.includes("agent")}
        >
          <option value="">Keep the current agent</option>
          {agentChoices.map((item, index) => (
            <option key={JSON.stringify(item.choice)} value={index}>
              {item.label}
            </option>
          ))}
        </select>
      </label>
      {agentNextAfter && (
        <Button
          type="button"
          variant="outline"
          onClick={loadMoreAgents}
          disabled={busy || conflict || loadingAgents}
        >
          {loadingAgents ? "Loading more agents…" : "Load more agents"}
        </Button>
      )}
      <Button
        type="button"
        onClick={save}
        disabled={busy || conflict || loadingAgents || (placement === "" && agent === "")}
      >
        Save placement and agent
      </Button>
      {conflict && (
        <Button type="button" variant="outline" onClick={reload} disabled={busy}>
          Reload role placement
        </Button>
      )}
      {message && <p role="status">{message}</p>}
    </section>
  );
}
