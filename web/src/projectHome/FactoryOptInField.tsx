import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useProjects } from "@/hooks/useConversations";
import { getFactorySettings, setFactoryEnabled, writeErrorMessage } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";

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
export function FactoryOptInField({ projectId }: { projectId: string }) {
  const featureOn = isFeatureEnabled(useServerInfo(), "factory");
  const projects = useProjects({ enabled: featureOn });
  const own = projects.data?.some((project) => project.id === projectId) === true;
  return featureOn && own ? <OwnerFactorySwitch projectId={projectId} /> : null;
}

function OwnerFactorySwitch({ projectId }: { projectId: string }) {
  const queryClient = useQueryClient();
  const settings = useQuery({
    queryKey: ["factory", projectId, "opt-in"],
    queryFn: async () => {
      try {
        return await getFactorySettings(projectId);
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
    retry: false,
  });
  const toggle = useMutation({
    mutationFn: (enabled: boolean) => setFactoryEnabled(projectId, enabled),
    onSuccess: async (confirmed) => {
      queryClient.setQueryData(["factory", projectId, "opt-in"], confirmed);
      await queryClient.invalidateQueries({ queryKey: ["factory", projectId] });
    },
  });
  return (
    <div className="flex flex-col gap-1 text-sm">
      <FactoryOptInControl
        owner
        checked={settings.data?.enabled === true}
        disabled={settings.isPending || settings.isError || toggle.isPending}
        onCheckedChange={(enabled) => toggle.mutate(enabled)}
      />
      {settings.isError && (
        <Button type="button" size="sm" variant="outline" onClick={() => void settings.refetch()}>
          Try again
        </Button>
      )}
      {(settings.isError || toggle.isError) && (
        <p role="alert" className="text-destructive">
          {writeErrorMessage(toggle.error ?? settings.error)}
        </p>
      )}
    </div>
  );
}
