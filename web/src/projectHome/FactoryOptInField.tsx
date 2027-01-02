import { useMutation, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { FactoryIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useProjectConfig, useProjects } from "@/hooks/useConversations";
import {
  factoryKeys,
  getFactoryOptInSettings,
  type FactorySettings,
  type IdentityPage,
  setFactoryEnabled,
  writeErrorMessage,
} from "@/lib/factoryApi";
import { useProjectKanbanEnabled } from "@/lib/projectKanbanPreferences";
import { useNavigate } from "@/lib/routing";
import { creatorControlsFor } from "./useFactoryProject";
import { projectNeedsSetup } from "./FactorySetupProject";
import { projectLeadLandingPath } from "./projectHomeNavigation";
import { useStartFactoryLead } from "./useFactoryLead";
import type { ProjectConfig } from "@/lib/projectsApi";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  factoryRuntimeConfigIssue,
  type FactoryRuntimeConfigIssue,
} from "@/lib/factoryRuntimeConfig";

const ENABLE_RUNTIME_GUIDANCE: Record<FactoryRuntimeConfigIssue["code"], string> = {
  host: "Choose and save a host in project settings before turning on Factory.",
  workspace_missing:
    "Choose and save a working directory on the selected host before turning on Factory.",
  workspace_relative:
    "Choose and save an absolute working directory in project settings before turning on Factory.",
};

/** The shared creator-controls control; creation saves the choice after the project exists. */
export function FactoryOptInControl({
  creatorControls,
  checked,
  disabled,
  onCheckedChange,
  saveImmediately = true,
}: {
  creatorControls: boolean;
  checked: boolean;
  disabled?: boolean;
  onCheckedChange: (enabled: boolean) => void;
  saveImmediately?: boolean;
}) {
  if (!creatorControls) return null;
  return (
    <div className="flex flex-col gap-1 text-sm">
      <div className="flex items-center justify-between gap-3">
        <span className="flex items-center gap-2 font-medium">
          <FactoryIcon className="size-4 text-primary" aria-hidden="true" />
          Factory
        </span>
        <Switch
          aria-label="Factory"
          checked={checked}
          disabled={disabled}
          onCheckedChange={onCheckedChange}
        />
      </div>
      <p className="text-muted-foreground">
        A ticket board where a team of agents collaborate on your tickets.
        {saveImmediately &&
          " Changes save immediately, independently of the project settings form."}
      </p>
    </div>
  );
}

/** Read the server capability before offering the Factory switch. */
export function FactoryOptInField({
  projectId,
  projectName,
  onEnabledChange,
  onPendingChange,
  onOpenLead,
  prepareEnable,
  disabled = false,
}: {
  projectId: string;
  projectName?: string;
  onEnabledChange?: (enabled: boolean) => void;
  onOpenLead?: () => boolean;
  onPendingChange?: (pending: boolean) => void;
  prepareEnable?: () => Promise<ProjectConfig | undefined>;
  disabled?: boolean;
}) {
  const featureOn = isFeatureEnabled(useServerInfo(), "factory");
  const projects = useProjects({ enabled: featureOn });
  const own = projects.data?.find((project) => project.id === projectId);
  const settings = useQuery({
    queryKey: factoryKeys.optIn(projectId),
    queryFn: () => getFactoryOptInSettings(projectId),
    enabled: featureOn,
    retry: false,
  });
  const creatorControls = creatorControlsFor(settings.data, own !== undefined);
  return featureOn && creatorControls ? (
    <ProjectFactorySwitch
      settings={settings}
      key={projectId}
      projectName={projectName ?? own?.name ?? ""}
      owner={own !== undefined}
      onOpenLead={onOpenLead}
      projectId={projectId}
      onEnabledChange={onEnabledChange}
      onPendingChange={onPendingChange}
      prepareEnable={prepareEnable}
      disabled={disabled}
    />
  ) : null;
}

function ProjectFactorySwitch({
  settings,
  owner,
  projectName,
  projectId,
  onEnabledChange,
  onPendingChange,
  onOpenLead,
  prepareEnable,
  disabled,
}: {
  projectId: string;
  onEnabledChange?: (enabled: boolean) => void;
  onOpenLead?: () => boolean;
  onPendingChange?: (pending: boolean) => void;
  prepareEnable?: () => Promise<ProjectConfig | undefined>;
  disabled: boolean;
  projectName: string;
  owner: boolean;
  settings: UseQueryResult<FactorySettings | null, Error>;
}) {
  const navigate = useNavigate();
  const projectKanban = useProjectKanbanEnabled();
  const startLead = useStartFactoryLead();
  const queryClient = useQueryClient();
  const projectConfig = useProjectConfig(owner ? projectId : null);
  const [runtimeError, setRuntimeError] = useState<string | null>(null);

  const toggle = useMutation({
    mutationFn: async (enabled: boolean) => {
      if (enabled && prepareEnable) {
        const config = await prepareEnable();
        if (!config) return null;
        const issue = factoryRuntimeConfigIssue(config);
        if (issue) throw new Error(issue.message);
      }
      const confirmed = await setFactoryEnabled(projectId, enabled);
      // Factory stays enabled even when the Lead can't start. The board handles recovery.
      const start = confirmed.enabled
        ? startLead.mutateAsync(projectId).catch(() => undefined)
        : undefined;
      queryClient.setQueryData(factoryKeys.optIn(projectId), confirmed);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["factory", projectId] }),
        queryClient.invalidateQueries({ queryKey: ["projects"], exact: true }),
      ]);
      return { confirmed, leadSessionId: await start };
    },
  });
  const enabled = settings.data?.enabled === true;
  useEffect(() => {
    if (settings.data !== undefined) onEnabledChange?.(enabled);
  }, [enabled, onEnabledChange, settings.data]);
  useEffect(() => onPendingChange?.(toggle.isPending), [onPendingChange, toggle.isPending]);
  useEffect(
    () => () => {
      onEnabledChange?.(false);
      onPendingChange?.(false);
    },
    [onEnabledChange, onPendingChange],
  );
  const changeEnabled = (next: boolean) => {
    if (next && !owner) return;
    setRuntimeError(null);
    if (next && !prepareEnable) {
      if (projectConfig.isPending) {
        setRuntimeError("Wait for the project's runtime settings to load, then try again.");
        return;
      }
      if (projectConfig.isError) {
        setRuntimeError("Reload the project's runtime settings before turning on Factory.");
        return;
      }
      const issue = factoryRuntimeConfigIssue(projectConfig.data ?? {});
      if (issue) {
        setRuntimeError(ENABLE_RUNTIME_GUIDANCE[issue.code]);
        return;
      }
    }
    // The first enable creates just the Lead. Disabling Factory keeps its config and team.
    const firstEnable =
      settings.data === null && projectConfig.data && !("factory" in projectConfig.data);
    toggle.mutate(next, {
      onSuccess: (result) => {
        if (!result) return;
        const { confirmed, leadSessionId } = result;
        const current = queryClient.getQueryState<FactorySettings | null>(
          factoryKeys.optIn(projectId),
        );
        if (!confirmed.enabled || current?.status !== "success" || !current.data?.enabled) return;
        const roster = queryClient.getQueryData<IdentityPage>(factoryKeys.identities(projectId));
        const roles =
          roster?.data ?? (firstEnable ? [{ is_lead: true, retired: null }] : undefined);
        const path = projectLeadLandingPath(projectName, projectId, leadSessionId, projectKanban);
        if (!path || !projectNeedsSetup(current.data.mandate, roles) || onOpenLead?.() === false)
          return;
        void navigate(path);
      },
    });
  };
  return (
    <div className="flex flex-col gap-1 text-sm">
      <FactoryOptInControl
        creatorControls
        checked={enabled}
        disabled={
          disabled ||
          settings.isPending ||
          settings.isError ||
          toggle.isPending ||
          (!enabled && !owner)
        }
        onCheckedChange={changeEnabled}
        saveImmediately={!prepareEnable}
      />
      {!owner && (
        <p className="text-muted-foreground">Only the project owner can turn Factory back on.</p>
      )}
      {prepareEnable && (
        <p className="text-muted-foreground">
          Factory turns on or off right away; turning it on also saves the settings above.
        </p>
      )}
      {settings.isError && (
        <Button type="button" size="sm" variant="outline" onClick={() => void settings.refetch()}>
          Try again
        </Button>
      )}
      {(runtimeError || settings.isError || toggle.isError) && (
        <p role="alert" className="text-destructive">
          {runtimeError ?? writeErrorMessage(toggle.error ?? settings.error)}
        </p>
      )}
    </div>
  );
}
