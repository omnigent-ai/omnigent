import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import type { useProjectAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { Button } from "@/components/ui/button";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { isNativeCodingAgent, nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { normalizeEffortLabel } from "@/lib/composerModelLabel";
import { cn } from "@/lib/utils";
import { ProjectModelPicker } from "./ProjectModelPicker";
import { AgentHarnessPicker } from "./NewChatDialog";

const NONE = "__none__";

// Radix defers restoring focus until after the next field may have opened.
function preserveModelSearchFocus(event: Event) {
  if (document.activeElement?.closest("[data-project-model-open]")) event.preventDefault();
}

/** A labeled row: label + optional hint on the left, the control on the right. */
export function ProjectSettingsField({
  label,
  hint,
  htmlFor,
  stacked = false,
  children,
}: {
  label: string;
  hint?: string;
  htmlFor?: string;
  /** Put the control under the label at full width, for long text. */
  stacked?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div
      className={cn(
        "flex flex-col gap-1.5",
        !stacked && "sm:flex-row sm:items-start sm:justify-between sm:gap-4",
      )}
    >
      <label htmlFor={htmlFor} className="flex flex-col pt-1.5">
        <span className="font-medium text-ui">{label}</span>
        {hint && <span className="text-muted-foreground text-sm">{hint}</span>}
      </label>
      <div className={cn(!stacked && "sm:w-64")}>{children}</div>
    </div>
  );
}

interface ProjectAgentFieldsProps {
  agentId: string | null;
  setAgentId: (value: string | null) => void;
  model: string;
  setModel: (value: string) => void;
  effort: string;
  setEffort: (value: string) => void;
  permissionMode: string;
  setPermissionMode: (value: string) => void;
  agents: AvailableAgent[];
  choices: ReturnType<typeof useProjectAgentModelChoices>;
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
  modelTargetLabel: string;
  preserveMissingModel?: boolean;
}

/** Shared project launch defaults for creation and settings. */
export function ProjectAgentFields({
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
  modelTargetLabel,
  preserveMissingModel = false,
  modelCatalogEmptyHint = "No model catalog available — pick a Host default (or connect a host) to choose from its models",
}: ProjectAgentFieldsProps) {
  const agentList = selectableSessionAgents(agents);
  const harnessEntries = agentList.filter(isNativeCodingAgent);
  const agentEntries = agentList.filter((agent) => !isNativeCodingAgent(agent));
  const selectedAgent = agentList.find((agent) => agent.id === agentId) ?? null;
  const agentLabel = selectedAgent?.display_name ?? "No default";
  const permissionModes = supportsProjectModes
    ? identityPermissionModes(permissionHarness, roleModes)
    : [];
  const modeUnavailable =
    permissionMode !== NONE && !permissionModes.some(({ value }) => value === permissionMode);
  const { modelOptions } = choices;
  const pinned = (value: string) => (value === NONE ? null : value);
  const resolvedModel = choices.resolveModelId(model);
  const storedModelMissing = model !== NONE && resolvedModel === undefined;
  const modelPickerEmpty = modelOptions.length === 0 && model === NONE;
  const supportsModelDefault = choices.harnessTakesModel;
  const scope = `${agentLabel} on ${modelTargetLabel}`;
  function modelHint() {
    if (choices.pending) return `Loading models for ${scope}…`;
    if (choices.unsupported)
      return `No models are available for ${scope}. Choose another agent or target.`;
    if (choices.unavailable) return `Couldn’t load models for ${scope}.`;
    if (modelOptions.length === 0) {
      return sandboxSelected
        ? `No models listed for ${scope}.`
        : `Models for ${scope}. ${modelCatalogEmptyHint}.`;
    }
    if (choices.usingBuiltInModels)
      return `Built-in choices for ${agentLabel}. Availability depends on ${modelTargetLabel}.`;
    if (choices.fromLastSession)
      return `Models reported by the last ${agentLabel} session on ${modelTargetLabel}.`;
    return `Models offered by ${modelTargetLabel} for ${agentLabel}.`;
  }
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
  const sameHarness = (left: string | null, right: string | null) =>
    canonicalNativeHarness(left ?? "") === canonicalNativeHarness(right ?? "");
  const selectAgent = (agent: AvailableAgent | null) => {
    if (agent && agent.id === agentId) return;
    const nextHarness = agentHarness(agent);
    // Model and effort belong to the shown agent's harness, which a last start can
    // change; the mode belongs to the saved harness when there is one.
    if (!agent || !sameHarness(nextHarness, agentHarness(selectedAgent))) {
      setModel(NONE);
      setEffort(NONE);
    }
    if (!sameHarness(nextHarness, permissionHarness || agentHarness(selectedAgent))) {
      setPermissionMode(NONE);
      onHarnessChange?.(nextHarness);
    }
    setAgentId(agent?.id ?? null);
  };
  return (
    <>
      <ProjectSettingsField label="Agent" hint="Default agent / harness for new sessions">
        <div className="flex flex-col items-end gap-1" data-testid={`${testIdPrefix}-agent`}>
          <AgentHarnessPicker
            agentEntries={agentEntries}
            harnessEntries={harnessEntries}
            effectiveAgentId={agentId}
            agentLabel={agentLabel}
            hasAgents={agentList.length > 0}
            loading={loading}
            entriesFailed={entriesFailed}
            disabled={disabled}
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
            onCloseAutoFocus={preserveModelSearchFocus}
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
          {agentId && (
            <Button
              type="button"
              disabled={disabled}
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

      {permissionModes.length > 0 && (
        <ProjectSettingsField
          label="Default permission mode"
          htmlFor={`${testIdPrefix}-permission-mode`}
          hint="Applies to roles without their own agent, harness or permission mode."
        >
          <Select
            value={modeUnavailable ? "" : permissionMode}
            onValueChange={setPermissionMode}
            onOpenChange={onDropdownOpenChange}
            disabled={disabled}
          >
            <SelectTrigger
              className="w-full"
              id={`${testIdPrefix}-permission-mode`}
              data-testid={`${testIdPrefix}-permission-mode`}
            >
              <SelectValue placeholder="Unavailable" />
            </SelectTrigger>
            <SelectContent
              position="popper"
              align="end"
              collisionPadding={8}
              onCloseAutoFocus={preserveModelSearchFocus}
              className="max-h-[min(14rem,var(--radix-select-content-available-height))]"
            >
              <SelectItem value={NONE}>Agent / harness default</SelectItem>
              {permissionModes.map(({ value, label }) => (
                <SelectItem key={value} value={value}>
                  {label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </ProjectSettingsField>
      )}

      {supportsModelDefault && (
        <ProjectModelPicker
          key={choices.scopeKey}
          id={`${testIdPrefix}-model`}
          scope={scope}
          hint={modelHint()}
          options={[{ id: NONE, label: "No default" }, ...modelOptions]}
          value={resolvedModel ?? model}
          onChange={selectModel}
          disabled={disabled || modelPickerEmpty}
        >
          {storedModelMissing &&
            (preserveMissingModel
              ? "The saved model isn’t listed. Saving keeps this default."
              : "This model isn’t listed here. Choose another model or No default.")}
        </ProjectModelPicker>
      )}

      {supportsEffortDefault && (
        <ProjectSettingsField
          label="Effort"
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
            <SelectTrigger className="w-full" data-testid={`${testIdPrefix}-effort`}>
              <SelectValue placeholder="No default" />
            </SelectTrigger>
            <SelectContent
              position="popper"
              align="end"
              collisionPadding={8}
              onCloseAutoFocus={preserveModelSearchFocus}
              className="max-h-[min(14rem,var(--radix-select-content-available-height))]"
            >
              <SelectItem value={NONE}>No default</SelectItem>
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
