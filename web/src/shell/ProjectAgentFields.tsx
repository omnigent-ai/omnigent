import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import type { useAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { Button } from "@/components/ui/button";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { identityPermissionModes } from "@/lib/factoryPermissionModes";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { isNativeCodingAgent, nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { normalizeEffortLabel } from "@/lib/composerModelLabel";
import { AgentHarnessPicker } from "./NewChatDialog";

const NONE = "__none__";

/** A labeled row: label + optional hint on the left, the control on the right. */
export function ProjectSettingsField({
  label,
  hint,
  htmlFor,
  children,
}: {
  label: string;
  hint?: string;
  htmlFor?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1.5 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
      <label htmlFor={htmlFor} className="flex flex-col pt-1.5">
        <span className="font-medium text-ui">{label}</span>
        {hint && <span className="text-muted-foreground text-sm">{hint}</span>}
      </label>
      <div className="sm:w-64">{children}</div>
    </div>
  );
}

interface ProjectAgentFieldsProps {
  inheritLabels?: Partial<Record<"agent" | "model" | "effort" | "permissionMode", string>>;
  agentDisabled?: boolean;
  permissionModeDisabled?: boolean;
  permissionModeOptions?: readonly { value: string; label: string }[];
  prefetchAgentDetails?: boolean;
  agentId: string | null;
  setAgentId: (value: string | null) => void;
  model: string;
  setModel: (value: string) => void;
  effort: string;
  setEffort: (value: string) => void;
  permissionMode: string;
  setPermissionMode: (value: string) => void;
  agents: AvailableAgent[];
  choices: ReturnType<typeof useAgentModelChoices>;
  permissionHarness: string | null | undefined;
  onHarnessChange?: (harness: string | null) => void;
  supportsProjectModes: boolean;
  roleModes: Readonly<Record<string, string>> | undefined;
  host: Host | null | undefined;
  sandboxSelected: boolean;
  disabled: boolean;
  loading?: boolean;
  entriesFailed?: boolean;
  onDropdownOpenChange: (open: boolean) => void;
  testIdPrefix?: string;
  modelCatalogEmptyHint?: string;
}

/** Shared project launch defaults for creation and settings. */
export function ProjectAgentFields({
  inheritLabels,
  agentDisabled,
  permissionModeDisabled,
  permissionModeOptions,
  prefetchAgentDetails,
  agentId,
  setAgentId,
  model,
  setModel,
  effort,
  setEffort,
  permissionMode,
  setPermissionMode,
  agents,
  choices,
  permissionHarness,
  supportsProjectModes,
  onHarnessChange,
  roleModes,
  host: warningHost,
  sandboxSelected,
  disabled,
  loading,
  entriesFailed,
  onDropdownOpenChange,
  testIdPrefix = "project-settings",
  modelCatalogEmptyHint = "No model catalog available — pick a Host default (or connect a host) to choose from its models",
}: ProjectAgentFieldsProps) {
  const agentList = selectableSessionAgents(agents);
  const harnessEntries = agentList.filter(isNativeCodingAgent);
  const agentEntries = agentList.filter((agent) => !isNativeCodingAgent(agent));
  const selectedAgent = agentList.find((agent) => agent.id === agentId) ?? null;
  const agentLabel =
    selectedAgent?.display_name ??
    (inheritLabels?.agent ? (agentId ?? inheritLabels.agent) : "No default");
  const permissionModes =
    permissionModeOptions ??
    (supportsProjectModes ? identityPermissionModes(permissionHarness, roleModes) : []);
  const modeUnavailable =
    permissionMode !== NONE && !permissionModes.some(({ value }) => value === permissionMode);
  const { modelOptions } = choices;
  const pinned = (value: string) => (value === NONE ? null : value);
  // Keep a stored model the current options don't list as a labeled fallback
  // item, so opening + saving the dialog doesn't silently drop the default.
  const storedModelMissing = model !== NONE && !modelOptions.some((m) => m.id === model);
  // Keep a supported model field visible when its host catalog is unavailable;
  // disable it with a hint until there are choices.
  const modelPickerEmpty = modelOptions.length === 0 && model === NONE;
  // Offer the control only for a model-taking harness; when it can only render
  // "No default" it stays visible but disabled with an explanatory hint.
  const supportsModelDefault = choices.harnessTakesModel;
  // A stored level a known ladder lacks would never apply, so show and save no default.
  const shown = choices.shownEffort(pinned(effort), pinned(model));
  const effortOptions = shown.options;
  const supportsEffortDefault = effortOptions !== null;
  const effortValue = shown.value ?? NONE;
  const effortDropped = shown.dropped;
  const storedEffortMissing = shown.missing;
  const effortPickerEmpty = (effortOptions ?? []).length === 0 && effortValue === NONE;
  const selectModel = (next: string) => {
    setModel(next);
    // Keep only the shown level, and only if the new model's ladder can run it.
    if (choices.effortClearsOnModel(pinned(effortValue), pinned(next))) setEffort(NONE);
  };
  const agentHarness = (agent: AvailableAgent | null) =>
    nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent?.harness ?? null;
  const selectAgent = (agent: AvailableAgent | null) => {
    if (agent && agent.id === agentId) return;
    const nextHarness = agentHarness(agent);
    const currentHarness = permissionHarness || agentHarness(selectedAgent) || "";
    if (canonicalNativeHarness(nextHarness ?? "") !== canonicalNativeHarness(currentHarness)) {
      setModel(NONE);
      setEffort(NONE);
      setPermissionMode(NONE);
      onHarnessChange?.(nextHarness);
    }
    setAgentId(agent?.id ?? null);
  };
  return (
    <>
      <ProjectSettingsField
        label="Agent"
        hint={inheritLabels?.agent ? undefined : "Default agent / harness for new sessions"}
      >
        <div className="flex flex-col items-end gap-1" data-testid={`${testIdPrefix}-agent`}>
          <AgentHarnessPicker
            agentEntries={agentEntries}
            harnessEntries={harnessEntries}
            effectiveAgentId={agentId}
            agentLabel={agentLabel}
            hasAgents={agentList.length > 0 || Boolean(inheritLabels?.agent)}
            loading={loading}
            entriesFailed={entriesFailed}
            disabled={disabled || agentDisabled}
            prefetchAgentDetails={prefetchAgentDetails}
            inheritOption={
              inheritLabels?.agent
                ? {
                    label: inheritLabels.agent,
                    selected: agentId === null,
                    // Re-picking the default, like re-picking an agent, changes nothing.
                    onSelect: () => agentId !== null && selectAgent(null),
                  }
                : undefined
            }
            host={warningHost}
            onSelectAgent={selectAgent}
            pendingAgent={null}
            pendingAgentId="__unused_pending_agent__"
            onSelectPending={() => {}}
            // No interactive create flow here, so hide the "Create custom
            // agent" action and leave the handler inert.
            onCreateCustomAgent={() => {}}
            allowCreateCustomAgent={false}
            sandboxSelected={sandboxSelected}
            // A modal dropdown can scroll inside the dialog's scroll lock;
            // the dialog's dismiss guard keeps its close from dismissing the form.
            dropdownModal
            onOpenChange={onDropdownOpenChange}
            // Bound the menu height so it scrolls inside the modal instead
            // of running off the bottom; fixed width matches the composer.
            contentClassName="max-h-80 w-80"
            contentAlign="end"
            // Match the sibling Select triggers and fill the field column.
            triggerClassName="h-8 w-full justify-between rounded-md border border-input bg-transparent px-3 text-foreground hover:bg-transparent hover:text-foreground"
            triggerLabelClassName="max-w-none flex-1 text-ui"
            triggerIcon={
              selectedAgent ? (
                <span
                  className="flex size-4 shrink-0 items-center justify-center"
                  data-testid={`${testIdPrefix}-agent-icon`}
                >
                  <ComposerAgentIcon agent={selectedAgent} />
                </span>
              ) : undefined
            }
          />
          {agentId && !inheritLabels?.agent && (
            <Button
              type="button"
              disabled={disabled || agentDisabled}
              variant="ghost"
              size="sm"
              className="h-auto p-0 text-muted-foreground text-sm hover:bg-transparent"
              onClick={() => selectAgent(null)}
            >
              Clear
            </Button>
          )}
        </div>
      </ProjectSettingsField>

      {(permissionModes.length > 0 || permissionModeOptions !== undefined) && (
        <ProjectSettingsField
          label={permissionModeOptions ? "Permission mode" : "Default permission mode"}
          htmlFor={`${testIdPrefix}-permission-mode`}
          hint={
            permissionModeOptions
              ? undefined
              : "Applies to roles without their own agent, harness or permission mode."
          }
        >
          <Select
            value={modeUnavailable ? "" : permissionMode}
            onValueChange={setPermissionMode}
            onOpenChange={onDropdownOpenChange}
            disabled={disabled || permissionModeDisabled}
          >
            <SelectTrigger
              className="w-full"
              id={`${testIdPrefix}-permission-mode`}
              data-testid={`${testIdPrefix}-permission-mode`}
            >
              <SelectValue placeholder="Unavailable" />
            </SelectTrigger>
            <SelectContent>
              {!permissionModeOptions && (
                <SelectItem value={NONE}>
                  {inheritLabels?.permissionMode ?? "Agent / harness default"}
                </SelectItem>
              )}
              {permissionModes.map(({ value, label }) => (
                <SelectItem key={value} value={value}>
                  {value === NONE ? (inheritLabels?.permissionMode ?? label) : label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </ProjectSettingsField>
      )}

      {supportsModelDefault && (
        <ProjectSettingsField
          label="Model"
          htmlFor={`${testIdPrefix}-model`}
          hint={
            modelPickerEmpty
              ? modelCatalogEmptyHint
              : "Default model for new sessions with this agent"
          }
        >
          <Select
            value={model}
            onValueChange={selectModel}
            onOpenChange={onDropdownOpenChange}
            disabled={disabled || modelPickerEmpty}
          >
            <SelectTrigger
              className="w-full"
              aria-label="Model"
              id={`${testIdPrefix}-model`}
              data-testid={`${testIdPrefix}-model`}
            >
              <SelectValue placeholder="No default" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={NONE}>{inheritLabels?.model ?? "No default"}</SelectItem>
              {modelOptions.map((m) => (
                <SelectItem key={m.id} value={m.id}>
                  {m.label}
                </SelectItem>
              ))}
              {storedModelMissing && <SelectItem value={model}>{model}</SelectItem>}
            </SelectContent>
          </Select>
        </ProjectSettingsField>
      )}

      {supportsEffortDefault && (
        <ProjectSettingsField
          label="Effort"
          htmlFor={`${testIdPrefix}-effort`}
          hint={
            effortDropped
              ? `The saved effort (${normalizeEffortLabel(effort)}) isn't available for this model; saving clears it.`
              : effortPickerEmpty
                ? "Pick a model or connect a host to see effort levels."
                : "Default reasoning effort for new sessions with this agent"
          }
        >
          <Select
            value={effortValue}
            onValueChange={setEffort}
            onOpenChange={onDropdownOpenChange}
            disabled={disabled || effortPickerEmpty}
          >
            <SelectTrigger
              className="w-full"
              aria-label="Effort"
              id={`${testIdPrefix}-effort`}
              data-testid={`${testIdPrefix}-effort`}
            >
              <SelectValue placeholder="No default" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={NONE}>{inheritLabels?.effort ?? "No default"}</SelectItem>
              {(effortOptions ?? []).map((e) => (
                <SelectItem key={e.value} value={e.value}>
                  {e.label}
                </SelectItem>
              ))}
              {storedEffortMissing && (
                <SelectItem value={effortValue}>{normalizeEffortLabel(effortValue)}</SelectItem>
              )}
            </SelectContent>
          </Select>
        </ProjectSettingsField>
      )}
    </>
  );
}
