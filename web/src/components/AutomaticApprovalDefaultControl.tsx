import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import {
  useAutomaticApprovalDefault,
  useSetAutomaticApprovalDefault,
} from "@/hooks/useAutomaticApprovalDefault";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { AUTOMATIC_APPROVAL_DEFAULT_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

/** The account-level switch that starts new sessions in automatic review. */
export function AutomaticApprovalDefaultControl() {
  const { available, enabled, query } = useAutomaticApprovalDefault();
  const setEnabled = useSetAutomaticApprovalDefault();
  if (!available) return null;
  const loaded = query.isSuccess;
  return (
    <SettingsItem
      entry={AUTOMATIC_APPROVAL_DEFAULT_ENTRY}
      className="flex flex-col gap-2"
      data-testid="automatic-approval-default-control"
    >
      <div className="flex items-start justify-between gap-6">
        <SettingsEntryLabel entry={AUTOMATIC_APPROVAL_DEFAULT_ENTRY} className="flex-1" />
        <Switch
          {...settingsControlProps(AUTOMATIC_APPROVAL_DEFAULT_ENTRY)}
          checked={setEnabled.isPending ? (setEnabled.variables ?? enabled) : enabled}
          disabled={!loaded || setEnabled.isPending}
          onCheckedChange={(next) =>
            setEnabled.mutate(next, {
              onError: () => toast.error("Couldn't save automatic approval. Try again."),
            })
          }
          data-testid="automatic-approval-default-toggle"
          className="mt-0.5 shrink-0"
          componentId="settings.general.automatic_approval_default"
        />
      </div>
      {query.isError && (
        <div className="flex items-center justify-between gap-6 text-ui">
          <span role="alert" className="text-destructive">
            Couldn't load automatic approval.
          </span>
          <Button
            {...settingsControlProps(AUTOMATIC_APPROVAL_DEFAULT_ENTRY, "retry")}
            variant="outline"
            size="sm"
            onClick={() => void query.refetch()}
            disabled={query.isFetching}
            data-testid="automatic-approval-default-retry"
            componentId="settings.general.automatic_approval_default.retry"
          >
            Retry
          </Button>
        </div>
      )}
    </SettingsItem>
  );
}
