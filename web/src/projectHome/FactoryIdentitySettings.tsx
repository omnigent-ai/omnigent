// A role's session settings: a sparse overlay on the project's session defaults.
// Managers change how its sessions think and spend; only the owner changes
// what runs with their credentials and where, and no mode that skips approval.

import type { ReactNode } from "react";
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
import type { ProjectIdentity } from "@/lib/factoryApi";
import {
  APPROVAL_SKIPPING_PERMISSION_MODES,
  canonicalNativeHarness,
  nativePermissionOptions,
} from "@/lib/nativeHarnessModes";
import { BRAIN_HARNESS_LABELS, useFactoryRoleModes } from "@/lib/agentLabels";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isSubagentRoutingSession } from "@/components/CostRoutingControl";
import {
  nativeCodingAgentForHarness,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";
import { identityPermissionModes, OFFERED_MODES } from "@/lib/factoryPermissionModes";
import { cn } from "@/lib/utils";
import { ProjectAgentFields, ProjectSettingsField } from "@/shell/ProjectAgentFields";
import { useAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { useHosts } from "@/hooks/useHosts";

export { identityPermissionModes } from "@/lib/factoryPermissionModes";

export type SessionOverrides = Record<string, unknown>;

/** Keys that choose what runs with the owner's credentials and where; the owner's alone. */
export const OWNER_ONLY_OVERRIDE_KEYS = [
  "harness",
  "permission_mode",
  "terminal_launch_args",
  "host_id",
  "workspace",
  "base_branch",
  "use_worktree",
  "mcp_services",
];

const OWNER_SETTING_LABELS: Record<string, string> = {
  agent_id: "Agent",
  harness: "Harness",
  permission_mode: "Permission mode",
  terminal_launch_args: "Terminal arguments",
  host_id: "Host",
  workspace: "Workspace",
  base_branch: "Base branch",
  use_worktree: "Worktree",
  mcp_services: "MCP services",
};

/** Modes that skip approval, as the server lists them; none is ever offered. */
export const APPROVAL_SKIPPING_MODES = APPROVAL_SKIPPING_PERMISSION_MODES;

/** *overrides* with *key* set to *value*, or without it when *value* is empty. */
function withOverride(overrides: SessionOverrides, key: string, value: unknown): SessionOverrides {
  const kept = Object.entries(overrides).filter(([name]) => name !== key);
  if (value !== undefined && value !== "") kept.push([key, value]);
  return Object.fromEntries(kept);
}

/** Normalize free-text settings at submission, including keyboard submission without blur. */
export function normalizedOverrides(overrides: SessionOverrides): SessionOverrides {
  let normalized = overrides;
  for (const key of ["model", "effort"]) {
    if (typeof overrides[key] === "string")
      normalized = withOverride(normalized, key, overrides[key].trim());
  }
  return normalized;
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

const INHERIT = "__none__";
const ignoreDropdownChange = () => {};

type IdentityPermissionView = Pick<
  ProjectIdentity,
  | "saved_permission_mode"
  | "effective_harness"
  | "effective_permission_mode"
  | "available_permission_modes"
>;

function permissionModeLabel(harness: string | null | undefined, mode: string | null | undefined) {
  const canonical = canonicalNativeHarness(harness ?? "");
  const value = canonical === "codex-native" && mode === "default" ? "approve-for-me" : mode;
  const options = OFFERED_MODES[canonical]?.modes ?? nativePermissionOptions(canonical);
  return options.find((option) => option.value === value)?.label;
}

function projectDefaultLabel(detail: string | undefined) {
  return detail ? `Project default (${detail})` : "Project default";
}

function effectiveHint(
  harness: string | null | undefined,
  mode: string | null | undefined,
  inherited: boolean,
) {
  if (!inherited) return "Set for this role";
  const harnessName =
    nativeCodingAgentForHarness(harness)?.displayName ?? BRAIN_HARNESS_LABELS[harness ?? ""];
  const modeName = permissionModeLabel(harness, mode);
  const details = [harnessName, modeName].filter(Boolean).join(", ");
  return projectDefaultLabel(details);
}

/** What a Manager's read-only Permission mode shows: the inherited default, or that the role sets its own. */
function managerPermissionLabel(
  permission: IdentityPermissionView | undefined,
  configuredByOwner: readonly string[],
) {
  const inherited =
    permission?.saved_permission_mode == null &&
    !configuredByOwner.some((key) => ["agent_id", "harness", "permission_mode"].includes(key));
  const harness = canonicalNativeHarness(permission?.effective_harness ?? "");
  // Cursor and Devin roles have no project default to fall back on.
  if (
    inherited &&
    !permission?.effective_permission_mode &&
    (harness === "cursor-native" || harness === "devin-native")
  )
    return "Not set";
  return effectiveHint(
    permission?.effective_harness,
    permission?.effective_permission_mode,
    inherited,
  );
}

/** Managers edit open settings; hidden owner settings pass through unchanged. */
export function IdentitySessionSettings({
  projectId,
  overrides,
  onChange,
  agentId,
  agentChanged = false,
  onAgentChange,
  agentSelectionSupported,
  ownerSet,
  permission: savedPermission,
  owner,
  canEdit,
  className,
  onDropdownOpenChange = ignoreDropdownChange,
}: {
  projectId: string;
  overrides: SessionOverrides;
  onChange: (next: SessionOverrides) => void;
  agentId: string | null;
  agentChanged?: boolean;
  onAgentChange: (next: string | null) => void;
  agentSelectionSupported: boolean;
  ownerSet?: string[];
  permission?: IdentityPermissionView;
  owner: boolean;
  canEdit: boolean;
  className?: string;
  onDropdownOpenChange?: (open: boolean) => void;
}) {
  const info = useServerInfo();
  const project = useProjectConfig(owner ? projectId : null);
  const permission = owner && agentChanged ? undefined : savedPermission;
  const configuredByOwner = ownerSet ?? [
    ...(agentId !== null ? ["agent_id"] : []),
    ...OWNER_ONLY_OVERRIDE_KEYS.filter((key) => key in overrides),
  ];
  // A server that sends the permission fields shows the mode in its own row, not in this list.
  const permissionShown = permission?.saved_permission_mode !== undefined;
  const ownerLines = permissionShown
    ? configuredByOwner.filter((key) => key !== "permission_mode")
    : configuredByOwner;
  const set = (key: string, value: unknown) => onChange(withOverride(overrides, key, value));
  const text = (key: string) => (typeof overrides[key] === "string" ? overrides[key] : "");
  const routingEnabled = info !== "loading" && info.smart_routing_enabled;
  const routingFields = (harness: string | null | undefined) => {
    const canonical = canonicalNativeHarness(harness ?? "");
    const costControl = text("cost_control") || (owner ? project.data?.cost_control : undefined);
    // Role sessions start at the top level; native spawn hooks need a routed launch.
    const subagentEligible =
      (!canonical && costControl === "on") ||
      (Boolean(canonical) &&
        isSubagentRoutingSession({
          agentName: agentId ?? "role",
          parentSessionId: null,
          harness: canonical,
          labels: {},
          costControlModeOverride: costControl === "on" ? "on" : null,
        }));
    return (
      <>
        {(text("cost_control") || (routingEnabled && canonical !== "genie")) && (
          <SwitchSetting
            label="Cost control"
            onDropdownOpenChange={onDropdownOpenChange}
            description="Picks a cheaper model per turn."
            inactive={info !== "loading" && !routingEnabled}
            value={text("cost_control")}
            disabled={!canEdit}
            onChange={(value) => set("cost_control", value)}
          />
        )}
        {(text("subagent_routing") || (routingEnabled && subagentEligible)) && (
          <SwitchSetting
            label="Subagent routing"
            onDropdownOpenChange={onDropdownOpenChange}
            description="Sends the agent’s sub-agent spawns to cheaper models."
            inactive={info !== "loading" && !routingEnabled}
            value={text("subagent_routing")}
            disabled={!canEdit}
            onChange={(value) => set("subagent_routing", value)}
          />
        )}
      </>
    );
  };
  return (
    <fieldset
      className={cn(
        "flex flex-col gap-3 rounded-lg border border-border/60 p-3 text-sm",
        className,
      )}
    >
      {!owner && (
        <p className="text-muted-foreground">
          Project defaults are hidden.{" "}
          {routingEnabled &&
            canonicalNativeHarness(permission?.effective_harness ?? "") !== "genie" && (
              <>Subagent routing may require Cost control to be on for this role. </>
            )}
          Saved routing settings can always be cleared.
        </p>
      )}
      {!owner && ownerLines.length > 0 && (
        <p className="text-muted-foreground">
          Set by owner:{" "}
          {ownerLines
            .map((key) => OWNER_SETTING_LABELS[key] ?? key.replaceAll("_", " "))
            .join(", ")}
          .
        </p>
      )}
      {!owner && (
        <div className="flex flex-col gap-3">
          <RoleAgentFields
            overrides={overrides}
            onChange={onChange}
            harness={permission?.effective_harness ?? ""}
            agentId={null}
            agents={[]}
            setAgentId={() => {}}
            agentDisabled
            permissionModeDisabled
            permissionMode={INHERIT}
            permissionModeOptions={[
              {
                value: INHERIT,
                label: managerPermissionLabel(permission, configuredByOwner),
              },
            ]}
            inheritLabels={{
              agent:
                ownerLines.includes("agent_id") || ownerLines.includes("harness")
                  ? "Set by owner"
                  : "Project defaults are hidden",
              model: "Project default",
              effort: "Project default",
            }}
            canEdit={canEdit}
            onDropdownOpenChange={onDropdownOpenChange}
          />
          {permission && permissionShown && (
            <PermissionReadOnly
              saved={permission.saved_permission_mode ?? null}
              availableModes={permission.available_permission_modes}
              harness={permission.effective_harness}
            />
          )}
          {routingFields(permission?.effective_harness)}
        </div>
      )}
      {typeof overrides.permission_mode === "string" &&
        APPROVAL_SKIPPING_MODES.has(overrides.permission_mode) && (
          <p role="alert" className="text-destructive">
            {owner
              ? "Choose a supported permission mode before saving session settings."
              : "Ask the project owner to choose a supported permission mode before saving session settings."}{" "}
            Instructions can still be saved separately.
          </p>
        )}
      {owner && (
        <OwnerSettings
          permission={permission}
          ownerSet={configuredByOwner}
          project={project}
          overrides={overrides}
          agentId={agentId}
          onAgentChange={onAgentChange}
          agentSelectionSupported={agentSelectionSupported}
          onChange={onChange}
          canEdit={canEdit}
          onDropdownOpenChange={onDropdownOpenChange}
          routingFields={routingFields}
        />
      )}
    </fieldset>
  );
}

function SwitchSetting({
  label,
  description,
  inactive,
  value,
  disabled,
  onChange,
  onDropdownOpenChange,
}: {
  onDropdownOpenChange: (open: boolean) => void;
  label: string;
  description: string;
  inactive: boolean;
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const fieldId = `factory-${label.toLowerCase().replaceAll(" ", "-")}`;
  return (
    <ProjectSettingsField label={label} hint={description} htmlFor={fieldId}>
      <Select
        value={value || INHERIT}
        disabled={disabled}
        onValueChange={(next) => onChange(next === INHERIT ? "" : next)}
        onOpenChange={onDropdownOpenChange}
      >
        <SelectTrigger aria-label={label} className="w-full" id={fieldId}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={INHERIT}>Project default</SelectItem>
          <SelectItem value="on">On</SelectItem>
          <SelectItem value="off">Off</SelectItem>
        </SelectContent>
      </Select>
      {inactive && <span className="text-xs text-muted-foreground">No effect on this server</span>}
    </ProjectSettingsField>
  );
}

/** A non-owner's read-only view of a role's saved permission mode. */
function PermissionReadOnly({
  saved,
  availableModes,
  harness,
}: {
  saved: string | null;
  availableModes?: string[];
  harness?: string | null;
}) {
  const modes = availableModes?.map((mode) => permissionModeLabel(harness, mode) ?? mode);
  const emptyModes = !harness || harness === "auto" ? "Decided when the session starts" : "None";
  return (
    <div className="flex flex-col gap-1 text-muted-foreground">
      <p>Saved: {saved ?? "inherited"}</p>
      <p>Available modes: {modes?.join(", ") || emptyModes}</p>
      <p>Only the project owner can change this.</p>
    </div>
  );
}

/** The owner's own keys: the agent and its permission mode, and any others set. */
function OwnerSettings({
  permission,
  ownerSet,
  project,
  overrides,
  onChange,
  agentId: ownAgentId,
  onAgentChange,
  agentSelectionSupported,
  canEdit,
  onDropdownOpenChange,
  routingFields,
}: {
  permission?: IdentityPermissionView;
  ownerSet: string[];
  project: ReturnType<typeof useProjectConfig>;
  overrides: SessionOverrides;
  onChange: (next: SessionOverrides) => void;
  agentId: string | null;
  onAgentChange: (next: string | null) => void;
  agentSelectionSupported: boolean;
  canEdit: boolean;
  onDropdownOpenChange: (open: boolean) => void;
  routingFields: (harness: string) => ReactNode;
}) {
  const projectConfig = project.data;
  const roleModes = useFactoryRoleModes();
  const ownAgent = ownAgentId ?? "";
  const agentId = ownAgent || projectConfig?.agent_id || "";
  const available = useAvailableAgents({ pinnedAgentIds: agentId ? [agentId] : [] });
  const agents = available.data ?? [];
  // Wait on the server's declared role modes too, which decide whether Pi offers any.
  const resolved =
    project.isSuccess &&
    available.isSuccess &&
    !available.isPlaceholderData &&
    roleModes !== undefined;
  const settingsFailed = project.isError || available.isError;
  const agentFor = (id: string) => agents.find((agent) => agent.id === id);
  const harnessOf = (id: string) =>
    agentFor(id)?.harness || nativeCodingAgentForAvailableAgent(agentFor(id))?.harness;
  const effectiveHarness = (id: string) =>
    canonicalNativeHarness(
      (typeof overrides.harness === "string" ? overrides.harness : projectConfig?.harness) ||
        harnessOf(id) ||
        "",
    );
  const harness = permission?.effective_harness ?? effectiveHarness(agentId);
  const modes = identityPermissionModes(harness, roleModes).filter(
    ({ value }) => permission?.available_permission_modes?.includes(value) ?? true,
  );
  const mode = typeof overrides.permission_mode === "string" ? overrides.permission_mode : "";
  const inheritsAgent =
    !ownAgent &&
    !("harness" in overrides) &&
    !ownerSet.some((key) => ["agent_id", "harness"].includes(key));
  const inheritsMode =
    !mode && permission?.saved_permission_mode == null && !ownerSet.includes("permission_mode");
  // The project's mode reaches a role only while the role keeps the project's harness.
  const projectModeWith = (roleOverrides: SessionOverrides) =>
    !roleOverrides.harness &&
    identityPermissionModes(projectConfig?.harness, roleModes).find(
      (option) => option.value === projectConfig?.permission_mode,
    );
  const projectMode = projectModeWith(overrides);
  const defaultLabel = projectDefaultLabel(
    permissionModeLabel(
      harness,
      (inheritsMode ? permission?.effective_permission_mode : undefined) ??
        (!ownAgent && projectMode ? projectMode.value : undefined) ??
        roleModes?.[harness],
    ),
  );
  const needsExplicitMode = (target: string, roleAgent: string, inherited = projectMode) =>
    (target === "cursor-native" || target === "devin-native") && (Boolean(roleAgent) || !inherited);
  const displayedMode = harness === "codex-native" && mode === "default" ? "approve-for-me" : mode;
  const modeOptions = needsExplicitMode(harness, ownAgent)
    ? modes
    : [{ value: INHERIT, label: defaultLabel }, ...modes];
  const unsupportedMode =
    Boolean(displayedMode) &&
    (permission?.available_permission_modes !== undefined
      ? !permission.available_permission_modes.includes(displayedMode)
      : resolved && Boolean(harness) && !modes.some((option) => option.value === displayedMode));
  const defaultAgent = agentFor(projectConfig?.agent_id || "");
  const projectHarness = canonicalNativeHarness(
    projectConfig?.harness || harnessOf(projectConfig?.agent_id || "") || "",
  );
  const inheritsModel = canonicalNativeHarness(harness) === projectHarness;
  const defaultHarness = canonicalNativeHarness(
    (inheritsAgent ? permission?.effective_harness : undefined) || projectHarness,
  );
  const agentInheritLabel = projectDefaultLabel(
    defaultAgent?.display_name ||
      defaultAgent?.name ||
      nativeCodingAgentForHarness(defaultHarness)?.displayName ||
      BRAIN_HARNESS_LABELS[defaultHarness],
  );
  const canRemoveMode =
    APPROVAL_SKIPPING_MODES.has(mode) || unsupportedMode || (resolved && modes.length === 0);
  const others = OWNER_ONLY_OVERRIDE_KEYS.filter(
    (key) => (key !== "permission_mode" || canRemoveMode) && key in overrides,
  );
  function chooseAgent(next: string) {
    if (!resolved || !agentSelectionSupported) return;
    const pickedHarness = next
      ? nativeCodingAgentForAvailableAgent(agentFor(next))?.harness
      : undefined;
    const inheritedHarness = canonicalNativeHarness(
      projectConfig?.harness || harnessOf(next || projectConfig?.agent_id || "") || "",
    );
    const nextHarness = canonicalNativeHarness(pickedHarness || inheritedHarness);
    let changed = withOverride(
      overrides,
      "harness",
      nextHarness !== inheritedHarness ? nextHarness : undefined,
    );
    onAgentChange(next || null);
    const offered = identityPermissionModes(nextHarness, roleModes);
    if (nextHarness !== canonicalNativeHarness(harness)) {
      changed = withOverride(changed, "model", undefined);
      changed = withOverride(changed, "effort", undefined);
      changed = withOverride(changed, "permission_mode", undefined);
    }
    // A Cursor or Devin role with no mode to inherit, even on the same harness, needs its own.
    if (!changed.permission_mode && needsExplicitMode(nextHarness, next, projectModeWith(changed)))
      changed = withOverride(changed, "permission_mode", offered[0]?.value);
    onChange(changed);
  }
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-3">
        <RoleAgentFields
          overrides={overrides}
          onChange={onChange}
          harness={harness}
          agentId={ownAgentId}
          setAgentId={(next) => chooseAgent(next ?? "")}
          agents={agents}
          agentDisabled={!resolved || !agentSelectionSupported}
          permissionModeDisabled={!resolved || modes.length === 0}
          permissionModeOptions={modeOptions}
          permissionMode={unsupportedMode ? "" : displayedMode || INHERIT}
          inheritLabels={{
            agent: agentInheritLabel,
            // The project's model and effort only apply to a role on the project's harness.
            model: projectDefaultLabel(
              inheritsModel ? (projectConfig?.model ?? undefined) : undefined,
            ),
            effort: projectDefaultLabel(
              inheritsModel && typeof projectConfig?.effort === "string"
                ? projectConfig.effort
                : undefined,
            ),
            permissionMode: defaultLabel,
          }}
          canEdit={canEdit}
          inheritedModel={inheritsModel ? (projectConfig?.model ?? null) : undefined}
          hostId={
            typeof overrides.host_id === "string" ? overrides.host_id : projectConfig?.host_id
          }
          loading={!resolved}
          entriesFailed={available.isError}
          onDropdownOpenChange={onDropdownOpenChange}
        />
        {routingFields(harness)}
      </div>
      {harness && (
        <p className="text-muted-foreground">
          Effective harness:{" "}
          {nativeCodingAgentForHarness(harness)?.displayName ??
            BRAIN_HARNESS_LABELS[harness] ??
            harness}
        </p>
      )}
      {!agentSelectionSupported && (
        <p className="text-muted-foreground">Agent selection is unavailable on this server.</p>
      )}
      {!resolved && (
        <p role="status" className="text-muted-foreground">
          {settingsFailed
            ? "Couldn't load session defaults or agents. Reopen Team to try again."
            : "Loading session defaults and agents…"}
        </p>
      )}
      {resolved && harness.endsWith("-native") && modes.length === 0 && (
        <p role="alert" className="text-destructive">
          This harness has no supported permission mode for Factory role sessions.
        </p>
      )}
      {(unsupportedMode || (resolved && needsExplicitMode(harness, ownAgent) && !mode)) && (
        <p role="alert" className="text-destructive">
          {unsupportedMode
            ? "This permission mode is not offered for the selected harness. New sessions may be refused until it is changed."
            : "Choose a permission mode before starting a session on this harness."}
        </p>
      )}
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

/** Adapts the sparse role overlay to the shared project fields without saving inherited values. */
function RoleAgentFields({
  overrides,
  onChange,
  harness,
  canEdit,
  hostId,
  inheritedModel,
  ...fields
}: {
  overrides: SessionOverrides;
  onChange: (next: SessionOverrides) => void;
  harness: string;
  canEdit: boolean;
  hostId?: string | null;
  inheritedModel?: string | null;
} & Pick<
  React.ComponentProps<typeof ProjectAgentFields>,
  | "agentId"
  | "setAgentId"
  | "agents"
  | "agentDisabled"
  | "permissionModeDisabled"
  | "permissionModeOptions"
  | "inheritLabels"
  | "onDropdownOpenChange"
  | "loading"
  | "entriesFailed"
> & { permissionMode?: string }) {
  // The page already owns host discovery; this observer reads its shared cache only.
  const hosts = useHosts({ enabled: false });
  const onlineHosts = (hosts.data ?? []).filter((entry) => entry.status === "online");
  const host = onlineHosts.find((entry) => entry.host_id === hostId) ?? onlineHosts[0] ?? null;
  const agent = fields.agents.find((entry) => entry.id === fields.agentId);
  const choiceAgent = harness
    ? { name: nativeCodingAgentForHarness(harness)?.agentName ?? harness, harness }
    : (agent ?? null);
  const choices = useAgentModelChoices(choiceAgent, host?.host_id ?? null, { poll: false });
  const text = (key: string) =>
    typeof overrides[key] === "string" && overrides[key] ? overrides[key] : INHERIT;
  let pending = overrides;
  const set = (key: string, value: string) => {
    pending = withOverride(pending, key, value === INHERIT ? undefined : value);
    onChange(pending);
  };
  // A hidden or unrelated project model has no known effort ladder.
  const resolvedModel = (model: string | null) => model ?? inheritedModel;
  const effortLadder = (model: string | null) => {
    const resolved = resolvedModel(model);
    return resolved === undefined ? null : choices.effortLadder(resolved);
  };
  const knownEffortLevels = (model: string | null) => {
    const resolved = resolvedModel(model);
    return resolved === undefined ? null : choices.knownEffortLevels(resolved);
  };
  const freeTextModel = !choices.harnessTakesModel || choices.modelOptions.length === 0;
  const freeTextEffort = !effortLadder(text("model") === INHERIT ? null : text("model"))?.length;
  const roleChoices = {
    ...choices,
    harnessTakesModel: !freeTextModel,
    effortLadder,
    knownEffortLevels,
    effortClearsOnModel: (effort: string | null, model: string | null) => {
      const known = knownEffortLevels(model);
      return (
        effort === null || (known !== null && !known.some((option) => option.value === effort))
      );
    },
    shownEffort: (effort: string | null, model: string | null) => {
      const options = effortLadder(model);
      return {
        options: freeTextEffort ? null : options,
        value: effort,
        dropped: false,
        missing: effort !== null && !(options ?? []).some((option) => option.value === effort),
      };
    },
  };
  return (
    <>
      <ProjectAgentFields
        {...fields}
        model={text("model")}
        setModel={(value) => set("model", value)}
        effort={text("effort")}
        setEffort={(value) => set("effort", value)}
        permissionMode={fields.permissionMode ?? text("permission_mode")}
        setPermissionMode={(value) => set("permission_mode", value)}
        choices={roleChoices}
        permissionHarness={harness}
        supportsProjectModes
        roleModes={undefined}
        host={host}
        sandboxSelected={false}
        disabled={!canEdit}
        prefetchAgentDetails={false}
        testIdPrefix="factory-identity"
        modelCatalogEmptyHint="No model catalog available."
      />
      {(["model", "effort"] as const)
        .filter((key) => (key === "model" ? freeTextModel : freeTextEffort))
        .map((key) => (
          <FreeTextSetting
            key={key}
            label={key === "model" ? "Model" : "Effort"}
            value={typeof overrides[key] === "string" ? overrides[key] : ""}
            readOnly={!canEdit}
            onChange={(value) => set(key, value)}
          />
        ))}
    </>
  );
}

/** A supported Model or Effort setting without a catalog-backed editor. */
function FreeTextSetting({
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
  const fieldId = `factory-identity-${label.toLowerCase()}-text`;
  return (
    <ProjectSettingsField label={label} htmlFor={fieldId}>
      <Input
        id={fieldId}
        aria-label={label}
        value={value}
        maxLength={200}
        readOnly={readOnly}
        placeholder="Project default"
        onChange={(event) => onChange(event.target.value)}
        onBlur={() => {
          if (!readOnly && value !== value.trim()) onChange(value.trim());
        }}
      />
    </ProjectSettingsField>
  );
}
