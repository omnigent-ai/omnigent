import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useProjectConfig, useProjects } from "@/hooks/useConversations";
import {
  factoryKeys,
  getFactoryOptInSettings,
  LEAD_IDENTITY_ID,
  setFactoryEnabled,
  startIdentitySession,
  writeErrorMessage,
} from "@/lib/factoryApi";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  factoryRuntimeConfigIssue,
  type FactoryRuntimeConfigIssue,
} from "@/lib/factoryRuntimeConfig";
import { FactoryReviewerStatus } from "./FactoryReviewerStatus";
import { hasReviewWorkflow } from "./useFactoryProject";

const ENABLE_RUNTIME_GUIDANCE: Record<FactoryRuntimeConfigIssue["code"], string> = {
  host: "Choose and save a host in project settings before turning on Factory.",
  workspace_missing:
    "Choose and save a working directory on the selected host before turning on Factory.",
  workspace_relative:
    "Choose and save an absolute working directory in project settings before turning on Factory.",
};

/** The shared owner-only control; creation saves the choice after the project exists. */
export function FactoryOptInControl({
  owner,
  checked,
  disabled,
  onCheckedChange,
  saveImmediately = true,
}: {
  owner: boolean;
  checked: boolean;
  disabled?: boolean;
  onCheckedChange: (enabled: boolean) => void;
  saveImmediately?: boolean;
}) {
  if (!owner) return null;
  return (
    <div className="flex flex-col gap-1 text-sm">
      <div className="flex items-center justify-between gap-3">
        <span>Factory</span>
        <Switch
          aria-label="Factory"
          checked={checked}
          disabled={disabled}
          onCheckedChange={onCheckedChange}
        />
      </div>
      <p className="text-muted-foreground">
        A ticket board and a team of roles whose sessions run as you. Turning it off hides them and
        keeps their data.{" "}
        {saveImmediately
          ? "Changes save immediately, independently of the project settings form."
          : checked
            ? "Factory will be turned on after the project is created."
            : "Factory will stay off after the project is created."}
      </p>
    </div>
  );
}

/** Mount the Factory request only for the owner while their personal rollout is enabled. */
export function FactoryOptInField({
  projectId,
  onEnabledChange,
  onPendingChange,
  disabled = false,
}: {
  projectId: string;
  onEnabledChange?: (enabled: boolean) => void;
  onPendingChange?: (pending: boolean) => void;
  disabled?: boolean;
}) {
  const featureOn = isFeatureEnabled(useServerInfo(), "factory");
  const projects = useProjects({ enabled: featureOn });
  const own = projects.data?.some((project) => project.id === projectId) === true;
  return featureOn && own ? (
    <OwnerFactorySwitch
      projectId={projectId}
      onEnabledChange={onEnabledChange}
      onPendingChange={onPendingChange}
      disabled={disabled}
    />
  ) : null;
}

function OwnerFactorySwitch({
  projectId,
  onEnabledChange,
  onPendingChange,
  disabled,
}: {
  projectId: string;
  onEnabledChange?: (enabled: boolean) => void;
  onPendingChange?: (pending: boolean) => void;
  disabled: boolean;
}) {
  const queryClient = useQueryClient();
  const projectConfig = useProjectConfig(projectId);
  const [runtimeError, setRuntimeError] = useState<string | null>(null);
  const settings = useQuery({
    queryKey: factoryKeys.optIn(projectId),
    queryFn: () => getFactoryOptInSettings(projectId),
    retry: false,
  });
  const toggle = useMutation({
    mutationFn: (enabled: boolean) => setFactoryEnabled(projectId, enabled),
    onSuccess: async (confirmed) => {
      // Best effort: Factory stays on even when the Lead can't start yet, such as with no host.
      if (confirmed.enabled) {
        void startIdentitySession(projectId, LEAD_IDENTITY_ID)
          .then(() =>
            queryClient.invalidateQueries({ queryKey: factoryKeys.identities(projectId) }),
          )
          .catch(() => undefined);
      }
      queryClient.setQueryData(factoryKeys.optIn(projectId), confirmed);
      await queryClient.invalidateQueries({ queryKey: ["factory", projectId] });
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
    setRuntimeError(null);
    if (next) {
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
    toggle.mutate(next);
  };
  return (
    <div className="flex flex-col gap-1 text-sm">
      <FactoryOptInControl
        owner
        checked={enabled}
        disabled={disabled || settings.isPending || settings.isError || toggle.isPending}
        onCheckedChange={changeEnabled}
      />
      {settings.data?.enabled === true && (
        <FactoryReviewerStatus
          projectId={projectId}
          owner
          repair
          reviewWorkflow={hasReviewWorkflow(settings.data.review_stage)}
          label="Reviewer setup"
        />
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
