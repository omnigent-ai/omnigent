import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  getFactorySessionDefaults,
  updateFactorySessionDefaults,
  type FactorySessionDefaults as Defaults,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

export function FactorySessionDefaults({
  projectId,
  enabled,
}: {
  projectId: string;
  enabled: boolean;
}) {
  const [refused, setRefused] = useState(false);
  const defaults = useQuery({
    queryKey: ["factory", projectId, "session-defaults"],
    queryFn: () => getFactorySessionDefaults(projectId),
    enabled: enabled && !refused,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  if (
    refused ||
    (defaults.error instanceof ApiError && [401, 403, 404].includes(defaults.error.status))
  ) {
    return (
      <p role="status">
        Session defaults are read-only. Manager access is required to view or change them.
      </p>
    );
  }
  if (defaults.isError) {
    return <p role="status">Couldn't load session defaults. Reopen Advanced to try again.</p>;
  }
  if (!defaults.data) return <p>Session defaults are not loaded yet.</p>;
  return (
    <DefaultsForm
      key={`${projectId}:${defaults.data.model}:${defaults.data.effort}:${defaults.dataUpdatedAt}`}
      projectId={projectId}
      defaults={defaults.data}
      enabled={enabled}
      reload={() => defaults.refetch()}
      refuse={() => setRefused(true)}
    />
  );
}

function DefaultsForm({
  projectId,
  defaults,
  enabled,
  reload,
  refuse,
}: {
  projectId: string;
  defaults: Defaults;
  enabled: boolean;
  reload: () => Promise<unknown>;
  refuse: () => void;
}) {
  const [model, setModel] = useState(defaults.model ?? "");
  const [effort, setEffort] = useState(defaults.effort ?? "");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState(false);
  const editable = enabled && !busy && !conflict;
  async function save() {
    setBusy(true);
    setMessage("");
    try {
      await updateFactorySessionDefaults(projectId, {
        model: model.trim() || null,
        effort: effort || null,
        expected: { model: defaults.model, effort: defaults.effort },
      });
      await reload();
    } catch (error) {
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        refuse();
      } else if (error instanceof ApiError && error.status === 409) {
        setConflict(true);
        setMessage("Session defaults changed. Reload the current values before saving again.");
      } else {
        setMessage(error instanceof Error ? error.message : "Couldn't save session defaults.");
      }
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="space-y-3">
      <p>
        Managers can change the model and effort for new sessions. Sessions still run as the project
        owner; existing sessions do not change.
      </p>
      <p className="text-muted-foreground">
        Only the owner can change where and what runs as them.
      </p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt>Host</dt>
        <dd>{defaults.host_name ?? defaults.host_id ?? defaults.host_type ?? "Not configured"}</dd>
        <dt>Working directory</dt>
        <dd>{defaults.workspace ?? "Not configured"}</dd>
        <dt>Worktree</dt>
        <dd>
          {defaults.use_worktree == null
            ? "Not configured"
            : defaults.use_worktree
              ? "Enabled"
              : "Not enabled"}
        </dd>
        <dt>Base branch</dt>
        <dd>{defaults.base_branch ?? "Default branch"}</dd>
        <dt>Agent</dt>
        <dd>{defaults.agent_name ?? "Not configured"}</dd>
      </dl>
      {Object.entries(defaults.unavailable).map(([key, reason]) => (
        <p key={key} role="status">
          {reason}
        </p>
      ))}
      <label className="block space-y-1">
        <span>Default model</span>
        <Input
          value={model}
          placeholder="Agent default"
          disabled={!editable || !defaults.can_edit.includes("model")}
          onChange={(event) => setModel(event.target.value)}
        />
      </label>
      <label className="block space-y-1">
        <span>Default effort</span>
        <select
          className="rounded-md border bg-background p-2"
          value={effort}
          disabled={!editable || !defaults.can_edit.includes("effort")}
          onChange={(event) => setEffort(event.target.value)}
        >
          <option value="">Agent default</option>
          {["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"].map((value) => (
            <option key={value} value={value}>
              {value}
            </option>
          ))}
        </select>
      </label>
      {message && <p role="status">{message}</p>}
      {conflict ? (
        <Button variant="outline" onClick={() => void reload()}>
          Reload session defaults
        </Button>
      ) : (
        <Button disabled={!editable || defaults.can_edit.length === 0} onClick={() => void save()}>
          Save session defaults
        </Button>
      )}
    </div>
  );
}
