import { useEffect, useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { useAgentCatalog } from "@/hooks/useAvailableAgents";
import { useHosts } from "@/hooks/useHosts";
import { normalizeEffortLabel } from "@/lib/composerModelLabel";
import {
  getFactorySessionDefaults,
  updateFactorySessionDefaults,
  type FactorySessionDefaults as Defaults,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { FactoryAgentLabel } from "./FactoryHarnessLabel";

/** Select sentinel for "Agent default"; Radix Select can't hold an empty value. */
const AGENT_DEFAULT = "__agent_default__";
const ALL_EFFORTS = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
  "ultra",
  "persistent",
].map((value) => ({ value, label: normalizeEffortLabel(value) }));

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
    staleTime: 0,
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
  if (defaults.isError && !defaults.data) {
    return <p role="status">Couldn't load session defaults. Reopen Advanced to try again.</p>;
  }
  if (!defaults.data) return <p>Session defaults are not loaded yet.</p>;
  return (
    <DefaultsForm
      key={projectId}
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
  defaults: initialDefaults,
  enabled,
  reload,
  refuse,
}: {
  projectId: string;
  defaults: Defaults;
  enabled: boolean;
  reload: () => Promise<{ data: Defaults | undefined; isSuccess: boolean }>;
  refuse: () => void;
}) {
  const [defaults, setDefaults] = useState(initialDefaults);
  // Project config isn't typed, so an empty or non-text saved value reads as no default.
  const [model, setModel] = useState(textOrNull(defaults.model));
  const [effort, setEffort] = useState(textOrNull(defaults.effort));
  const [busy, setBusy] = useState(false);
  const modelId = useId();
  const effortId = useId();
  // The project's agent from this viewer's catalog, else its harness from the server,
  // since a Manager can't list the owner's private agent. Reads pause while inactive.
  const { data: agents } = useAgentCatalog(enabled && defaults.agent_id !== null);
  const listed = agents?.find((a) => a.id === defaults.agent_id) ?? null;
  const agent = listed ?? (defaults.harness ? { name: "", harness: defaults.harness } : null);
  // Live model catalogs are per host, so read only the project's own host, when this
  // viewer can reach it, never another host standing in for the owner's.
  const onlineHosts = (useHosts({ enabled }).data ?? []).filter((h) => h.status === "online");
  const catalogHostId = onlineHosts.find((h) => h.host_id === defaults.host_id)?.host_id ?? null;
  // One catalog read when the panel opens; the panel doesn't keep polling the host.
  const choices = useAgentModelChoices(agent, enabled ? catalogHostId : null, { poll: false });
  // A saved model or level the lists don't offer still shows, so nothing is lost silently.
  const modelMissing = model !== null && !choices.modelOptions.some((m) => m.id === model);
  // Unknown levels offer every level; a known ladder offers only its levels, none for a
  // model without effort, matching what a model change clears.
  const effortOptions = choices.knownEffortLevels(model) ?? ALL_EFFORTS;
  const effortMissing = effort !== null && !effortOptions.some((e) => e.value === effort);
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState(false);
  const editable = enabled && !busy && !conflict;
  const clean = model === textOrNull(defaults.model) && effort === textOrNull(defaults.effort);
  useEffect(() => {
    if (!enabled || busy || conflict || message || !clean || initialDefaults === defaults) return;
    setDefaults(initialDefaults);
    setModel(textOrNull(initialDefaults.model));
    setEffort(textOrNull(initialDefaults.effort));
  }, [busy, clean, conflict, defaults, enabled, initialDefaults, message]);
  function adoptDefaults(next: Defaults) {
    setDefaults(next);
    setModel(textOrNull(next.model));
    setEffort(textOrNull(next.effort));
    setMessage("");
    setConflict(false);
  }
  async function reloadDefaults() {
    const result = await reload();
    if (!result.isSuccess || !result.data) return false;
    adoptDefaults(result.data);
    return true;
  }
  async function reloadAfterConflict() {
    if (!(await reloadDefaults())) setMessage("Couldn't reload session defaults. Try again.");
  }
  async function save() {
    setBusy(true);
    setMessage("");
    try {
      const confirmed = await updateFactorySessionDefaults(projectId, {
        model,
        effort,
        expected: { model: defaults.model, effort: defaults.effort },
      });
      if (!(await reloadDefaults())) {
        adoptDefaults({ ...defaults, ...confirmed });
        setConflict(true);
        setMessage("Saved, but couldn't reload session defaults. Reload to continue.");
      }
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
        Managers can change the model and effort for new sessions. Team projects use team
        credentials; personal projects use the owner’s. Existing sessions do not change.
      </p>
      <p className="text-muted-foreground">
        The owner or a team project Manager can change launch settings.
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
        <dd>
          {defaults.agent_name == null ? (
            "Not configured"
          ) : (
            <FactoryAgentLabel name={defaults.agent_name} />
          )}
        </dd>
      </dl>
      {Object.entries(defaults.unavailable).map(([key, reason]) => (
        <p key={key} role="status">
          {reason}
        </p>
      ))}
      <div className="space-y-1">
        <label htmlFor={modelId} className="block">
          Default model
        </label>
        <Select
          value={model ?? AGENT_DEFAULT}
          onValueChange={(next) => {
            const picked = next === AGENT_DEFAULT ? null : next;
            setModel(picked);
            if (choices.effortClearsOnModel(effort, picked)) setEffort(null);
          }}
          disabled={!editable || !defaults.can_edit.includes("model")}
        >
          <SelectTrigger id={modelId} className="w-full">
            <SelectValue placeholder="Agent default" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={AGENT_DEFAULT}>Agent default</SelectItem>
            {choices.modelOptions.map((option) => (
              <SelectItem key={option.id} value={option.id}>
                {option.label}
              </SelectItem>
            ))}
            {modelMissing && <SelectItem value={model}>{model}</SelectItem>}
          </SelectContent>
        </Select>
        {choices.modelOptions.length === 0 && (
          <p className="text-muted-foreground text-sm">
            No model list is available for this agent here. Ask the owner or a team project Manager
            to choose a model in the project's settings.
          </p>
        )}
      </div>
      <div className="space-y-1">
        <label htmlFor={effortId} className="block">
          Default effort
        </label>
        <Select
          value={effort ?? AGENT_DEFAULT}
          onValueChange={(next) => setEffort(next === AGENT_DEFAULT ? null : next)}
          disabled={!editable || !defaults.can_edit.includes("effort")}
        >
          <SelectTrigger id={effortId} className="w-full">
            <SelectValue placeholder="Agent default" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={AGENT_DEFAULT}>Agent default</SelectItem>
            {effortOptions.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
            {effortMissing && (
              <SelectItem value={effort}>{normalizeEffortLabel(effort)}</SelectItem>
            )}
          </SelectContent>
        </Select>
      </div>
      {message && <p role="status">{message}</p>}
      {conflict ? (
        <Button variant="outline" onClick={() => void reloadAfterConflict()}>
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

function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}
