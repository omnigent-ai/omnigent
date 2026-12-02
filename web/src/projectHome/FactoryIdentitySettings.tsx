// A role's session settings: a sparse overlay on the project's session defaults.
// Managers change how its sessions think and spend; only the owner sees or changes
// what runs with their credentials and where, and no mode that skips approval.

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useProjectConfig } from "@/hooks/useConversations";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { CLAUDE_NATIVE_PERMISSION_MODES } from "@/lib/claudePermissionMode";
import {
  AGY_NATIVE_SKIP_MODES,
  CODEX_NATIVE_APPROVAL_MODES,
  CURSOR_NATIVE_EXEC_MODES,
  DEVIN_NATIVE_PERMISSION_MODES,
  canonicalNativeHarness,
} from "@/lib/nativeHarnessModes";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";

export type SessionOverrides = Record<string, unknown>;

/** Keys that choose what runs with the owner's credentials and where; the owner's alone. */
export const OWNER_ONLY_OVERRIDE_KEYS = [
  "agent_id",
  "harness",
  "permission_mode",
  "terminal_launch_args",
  "host_id",
  "workspace",
  "base_branch",
  "use_worktree",
  "mcp_services",
];

/** Modes that skip approval, as the server lists them; none is ever offered. */
export const APPROVAL_SKIPPING_MODES = new Set([
  "bypassPermissions",
  "dontAsk",
  "full-access",
  "bypass",
  "yolo",
  "skip",
  "dangerous",
]);

/**
 * The modes offered for each native harness, from most to least careful. Auto, or
 * the harness's own reviewer, is the most hands-off; a harness not listed offers none.
 */
const OFFERED_MODES: Record<
  string,
  { modes: { value: string; label: string }[]; offer: string[] }
> = {
  "claude-native": {
    modes: CLAUDE_NATIVE_PERMISSION_MODES,
    offer: ["default", "plan", "acceptEdits", "auto"],
  },
  "codex-native": {
    modes: CODEX_NATIVE_APPROVAL_MODES,
    offer: ["default", "read-only", "ask-for-approval", "approve-for-me"],
  },
  "cursor-native": {
    modes: CURSOR_NATIVE_EXEC_MODES,
    offer: ["default", "ask", "plan", "auto-review"],
  },
  "devin-native": {
    modes: DEVIN_NATIVE_PERMISSION_MODES,
    offer: ["normal", "accept-edits", "smart"],
  },
  "antigravity-native": { modes: AGY_NATIVE_SKIP_MODES, offer: ["default"] },
};

/** The permission modes a role on *harness* may be given; none that skips approval. */
export function identityPermissionModes(
  harness: string | null | undefined,
): { value: string; label: string }[] {
  const entry = harness ? OFFERED_MODES[canonicalNativeHarness(harness)] : undefined;
  if (!entry) return [];
  return entry.offer.flatMap((value) => {
    const mode = entry.modes.find((option) => option.value === value);
    return mode && !APPROVAL_SKIPPING_MODES.has(value) ? [{ value, label: mode.label }] : [];
  });
}

/** *overrides* with *key* set to *value*, or without it when *value* is empty. */
function withOverride(overrides: SessionOverrides, key: string, value: unknown): SessionOverrides {
  const kept = Object.entries(overrides).filter(([name]) => name !== key);
  if (value !== undefined && value !== "") kept.push([key, value]);
  return Object.fromEntries(kept);
}

/** Whether two overlays hold the same settings, whatever their key order. */
export function sameOverrides(first: SessionOverrides, second: SessionOverrides): boolean {
  const canonical = (overrides: SessionOverrides) =>
    JSON.stringify(
      Object.keys(overrides)
        .sort()
        .map((key) => [key, overrides[key]]),
    );
  return canonical(first) === canonical(second);
}

const INHERIT = "__inherit__";

/**
 * Edits *overrides* in place of the identity's stored ones. Managers change the
 * model, effort, cost control and subagent routing. Keys this caller can't see pass
 * through untouched, so a save never changes them.
 *
 * :param owner: The project is the caller's own, so its owner-only keys show.
 * :param canEdit: The caller may change this identity at all.
 */
export function IdentitySessionSettings({
  projectId,
  overrides,
  onChange,
  owner,
  canEdit,
}: {
  projectId: string;
  overrides: SessionOverrides;
  onChange: (next: SessionOverrides) => void;
  owner: boolean;
  canEdit: boolean;
}) {
  const set = (key: string, value: unknown) => onChange(withOverride(overrides, key, value));
  const text = (key: string) => (typeof overrides[key] === "string" ? overrides[key] : "");
  return (
    <fieldset className="flex flex-col gap-3 rounded-lg border border-border/60 p-3 text-sm">
      <legend className="px-1 font-medium">Session settings</legend>
      <p className="text-muted-foreground">Leave a setting empty to use the project’s default.</p>
      <div className="grid gap-3 sm:grid-cols-2">
        <TextSetting
          label="Model"
          value={text("model")}
          readOnly={!canEdit}
          onChange={(value) => set("model", value.trim())}
        />
        <TextSetting
          label="Effort"
          value={text("effort")}
          readOnly={!canEdit}
          onChange={(value) => set("effort", value.trim())}
        />
        <SwitchSetting
          label="Cost control"
          value={text("cost_control")}
          disabled={!canEdit}
          onChange={(value) => set("cost_control", value)}
        />
        <SwitchSetting
          label="Subagent routing"
          value={text("subagent_routing")}
          disabled={!canEdit}
          onChange={(value) => set("subagent_routing", value)}
        />
      </div>
      {owner && (
        <OwnerSettings
          projectId={projectId}
          overrides={overrides}
          onChange={onChange}
          canEdit={canEdit}
        />
      )}
    </fieldset>
  );
}

function TextSetting({
  label,
  value,
  readOnly,
  onChange,
}: {
  label: string;
  value: string;
  readOnly: boolean;
  onChange: (value: string) => void;
}) {
  return (
    <label className="flex flex-col gap-1">
      <span>{label}</span>
      <Input
        aria-label={label}
        value={value}
        maxLength={200}
        readOnly={readOnly}
        placeholder="Project default"
        onChange={(event) => onChange(event.target.value)}
      />
    </label>
  );
}

function SettingSelect({
  label,
  value,
  disabled,
  onChange,
  options,
}: {
  label: string;
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
  options: { value: string; label: string }[];
}) {
  return (
    <label className="flex flex-col gap-1">
      <span>{label}</span>
      <Select
        value={value || INHERIT}
        disabled={disabled}
        onValueChange={(next) => onChange(next === INHERIT ? "" : next)}
      >
        <SelectTrigger aria-label={label} className="w-full">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((option) => (
            <SelectItem key={option.value} value={option.value}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </label>
  );
}

function SwitchSetting({
  label,
  value,
  disabled,
  onChange,
}: {
  label: string;
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  return (
    <SettingSelect
      label={label}
      value={value}
      disabled={disabled}
      onChange={onChange}
      options={[
        { value: INHERIT, label: "Project default" },
        { value: "on", label: "On" },
        { value: "off", label: "Off" },
      ]}
    />
  );
}

/** The owner's own keys: the agent and its permission mode, and any others set. */
function OwnerSettings({
  projectId,
  overrides,
  onChange,
  canEdit,
}: {
  projectId: string;
  overrides: SessionOverrides;
  onChange: (next: SessionOverrides) => void;
  canEdit: boolean;
}) {
  const projectConfig = useProjectConfig(projectId).data;
  const ownAgent = typeof overrides.agent_id === "string" ? overrides.agent_id : "";
  const agentId = ownAgent || projectConfig?.agent_id || "";
  const agents = useAvailableAgents({ pinnedAgentIds: agentId ? [agentId] : [] }).data ?? [];
  const agentFor = (id: string) => agents.find((agent) => agent.id === id);
  const harnessOf = (id: string) => nativeCodingAgentForAvailableAgent(agentFor(id))?.harness;
  const modes = identityPermissionModes(harnessOf(agentId));
  const mode = typeof overrides.permission_mode === "string" ? overrides.permission_mode : "";
  const modeOptions = [{ value: INHERIT, label: "The agent’s own setting" }, ...modes];
  // A stored mode this agent doesn't offer still shows, unless it skips approval.
  if (
    mode &&
    !modes.some((option) => option.value === mode) &&
    !APPROVAL_SKIPPING_MODES.has(mode)
  ) {
    modeOptions.push({ value: mode, label: mode });
  }
  const agentOptions = [
    { value: INHERIT, label: "Project default" },
    ...selectableSessionAgents(agents).map((agent) => ({
      value: agent.id,
      label: agent.display_name || agent.name,
    })),
  ];
  if (ownAgent && !agentOptions.some((option) => option.value === ownAgent)) {
    agentOptions.push({ value: ownAgent, label: ownAgent });
  }
  const others = OWNER_ONLY_OVERRIDE_KEYS.filter(
    (key) => key !== "agent_id" && key !== "permission_mode" && key in overrides,
  );
  function chooseAgent(next: string) {
    let changed = withOverride(overrides, "agent_id", next);
    // A mode belongs to its agent's harness, so one the new agent doesn't offer goes.
    const offered = identityPermissionModes(harnessOf(next || projectConfig?.agent_id || ""));
    if (mode && !offered.some((option) => option.value === mode)) {
      changed = withOverride(changed, "permission_mode", "");
    }
    onChange(changed);
  }
  return (
    <div className="flex flex-col gap-3 border-t border-border/60 pt-3">
      <p className="text-muted-foreground">
        Only you see these: they choose what runs as you, and where.
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
        <SettingSelect
          label="Agent"
          value={ownAgent}
          disabled={!canEdit}
          onChange={chooseAgent}
          options={agentOptions}
        />
        <SettingSelect
          label="Permission mode"
          value={mode}
          disabled={!canEdit || modeOptions.length === 1}
          onChange={(next) => onChange(withOverride(overrides, "permission_mode", next))}
          options={modeOptions}
        />
      </div>
      {others.length > 0 && (
        <ul className="flex flex-col gap-1" aria-label="Other settings for this role">
          {others.map((key) => (
            <li key={key} className="flex items-center gap-2">
              <code className="min-w-0 flex-1 truncate text-xs">
                {key}: {JSON.stringify(overrides[key])}
              </code>
              {canEdit && (
                <Button
                  type="button"
                  size="xs"
                  variant="ghost"
                  aria-label={`Remove ${key}`}
                  onClick={() => onChange(withOverride(overrides, key, undefined))}
                >
                  Remove
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
