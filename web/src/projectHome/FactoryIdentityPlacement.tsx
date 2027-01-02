import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  getIdentityPlacement,
  updateIdentityPlacement,
  type IdentityPlacementView,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { FactoryAgentLabel } from "./FactoryHarnessLabel";

const KEEP_AGENT = "__keep_agent__";

export function FactoryIdentityPlacement({
  projectId,
  identityId,
  onSaved,
  onUnsavedChange,
}: {
  projectId: string;
  identityId: string;
  onSaved: () => Promise<unknown>;
  onUnsavedChange: (unsaved: boolean) => void;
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
  if (placement.isError && !placement.data)
    return <PlacementLoadError retry={() => placement.refetch()} />;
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
        key={identityId}
        projectId={projectId}
        identityId={identityId}
        view={placement.data}
        loadError={placement.isError}
        reload={async () => (await placement.refetch()).isSuccess}
        refuse={setRefused}
        onUnsavedChange={onUnsavedChange}
        onSaved={async () => {
          await onSaved();
          await placement.refetch();
          setSaved(true);
        }}
      />
    </>
  );
}

function PlacementLoadError({ retry }: { retry: () => Promise<unknown> }) {
  return (
    <div className="flex items-center gap-2">
      <p role="status">Couldn't load placement.</p>
      <Button type="button" variant="outline" size="sm" onClick={() => retry()}>
        Retry
      </Button>
    </div>
  );
}

function PlacementForm({
  projectId,
  identityId,
  view,
  loadError,
  reload,
  refuse,
  onSaved,
  onUnsavedChange,
}: {
  projectId: string;
  identityId: string;
  view: IdentityPlacementView;
  loadError: boolean;
  reload: () => Promise<boolean>;
  refuse: (status: number) => void;
  onSaved: () => Promise<unknown>;
  onUnsavedChange: (unsaved: boolean) => void;
}) {
  const [placement, setPlacement] = useState("");
  const [agent, setAgent] = useState("");
  const [conflict, setConflict] = useState(false);
  const [message, setMessage] = useState("");
  const [expected, setExpected] = useState(view.expected);
  const [agentChoices, setAgentChoices] = useState(view.choices.agent);
  const [placementChoices, setPlacementChoices] = useState(view.choices.placement);
  const [agentNextAfter, setAgentNextAfter] = useState(view.agent_next_after);
  const [identityNextAfter, setIdentityNextAfter] = useState(view.identity_next_after);
  const [loadingChoices, setLoadingChoices] = useState(false);
  const saving = useMutation({
    mutationKey: ["factory", projectId, "identity-write", identityId],
    mutationFn: save,
  });
  const busy = saving.isPending;
  const dirty = placement !== "" || agent !== "" || busy;
  useEffect(() => {
    if (dirty) return;
    setExpected(view.expected);
    setAgentChoices(view.choices.agent);
    setPlacementChoices(view.choices.placement);
    setAgentNextAfter(view.agent_next_after);
    setIdentityNextAfter(view.identity_next_after);
  }, [view, dirty]);
  useEffect(() => {
    onUnsavedChange(dirty);
  }, [dirty, onUnsavedChange]);
  useEffect(() => () => onUnsavedChange(false), [onUnsavedChange]);
  async function reloadDraft() {
    if (await reload()) {
      setPlacement("");
      setAgent("");
      setConflict(false);
      setMessage("");
    }
  }
  async function loadMore(kind: "agent" | "identity") {
    const after = kind === "agent" ? agentNextAfter : identityNextAfter;
    if (!after) return;
    setLoadingChoices(true);
    setMessage("");
    try {
      const page = await getIdentityPlacement(
        projectId,
        identityId,
        kind === "agent" ? after : undefined,
        kind === "identity" ? after : undefined,
      );
      setAgentChoices((previous) => mergeChoices(previous, page.choices.agent));
      setPlacementChoices((previous) => mergeChoices(previous, page.choices.placement));
      if (kind === "agent") setAgentNextAfter(page.agent_next_after);
      else setIdentityNextAfter(page.identity_next_after);
    } catch (error) {
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        refuse(error.status);
      } else {
        setMessage("Couldn't load more choices. Try again.");
      }
    } finally {
      setLoadingChoices(false);
    }
  }
  async function save() {
    setMessage("");
    try {
      await updateIdentityPlacement(projectId, identityId, {
        ...(placement !== "" && { placement: placementChoices[Number(placement)].choice }),
        ...(agent !== "" && { agent: agentChoices[Number(agent)].choice }),
        expected,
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
    }
  }
  return (
    <section aria-label="Role placement" className="space-y-3 border-t pt-3">
      {loadError && <PlacementLoadError retry={reloadDraft} />}
      <p>
        Choose settings already set up for this project. Saving starts nothing and leaves running
        sessions alone.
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
        <dd>
          {view.agent_name == null ? (
            "Not configured"
          ) : (
            <FactoryAgentLabel name={view.agent_name} />
          )}
        </dd>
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
          {placementChoices.map((item, index) => (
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
        <Select
          value={agent || KEEP_AGENT}
          onValueChange={(value) => setAgent(value === KEEP_AGENT ? "" : value)}
          disabled={busy || conflict || !view.can_edit.includes("agent")}
        >
          <SelectTrigger aria-label="Role agent" className="w-full">
            <SelectValue />
          </SelectTrigger>
          <SelectContent position="popper" side="bottom" align="start">
            <SelectItem value={KEEP_AGENT}>Keep the current agent</SelectItem>
            {agentChoices.map((item, index) => (
              <SelectItem key={JSON.stringify(item.choice)} value={String(index)}>
                <FactoryAgentLabel name={item.label} />
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </label>
      {agentNextAfter && (
        <Button
          type="button"
          variant="outline"
          onClick={() => loadMore("agent")}
          disabled={busy || conflict || loadingChoices}
        >
          Load more agents
        </Button>
      )}
      {identityNextAfter && (
        <Button
          type="button"
          variant="outline"
          onClick={() => loadMore("identity")}
          disabled={busy || conflict || loadingChoices}
        >
          Load more role choices
        </Button>
      )}
      <Button
        type="button"
        onClick={() => saving.mutate()}
        disabled={busy || conflict || loadingChoices || (placement === "" && agent === "")}
      >
        Save placement and agent
      </Button>
      {conflict && (
        <Button type="button" variant="outline" onClick={reloadDraft} disabled={busy}>
          Reload role placement
        </Button>
      )}
      {message && <p role="status">{message}</p>}
    </section>
  );
}

function mergeChoices<Choice extends { choice: unknown }>(previous: Choice[], next: Choice[]) {
  const choices = new Map(previous.map((item) => [JSON.stringify(item.choice), item]));
  for (const item of next) choices.set(JSON.stringify(item.choice), item);
  return [...choices.values()];
}
